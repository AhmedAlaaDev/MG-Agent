"""Shipment references read from printed invoices: Bill of Lading, container and the other reference numbers.

The fields stay independent. A number is never taken as the B/L because its shape looks right: the B/L
must come from its printed label, and a container read, however garbled or truncated, is never a B/L.
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# OCR reads these letters where digits were printed, so comparisons treat them as the digit.
_OCR_DIGIT_LOOKALIKES = str.maketrans({"O": "0", "I": "1", "S": "5", "B": "8", "Z": "2"})

# A container read must still be this long after the missing final check digit is allowed for.
_MIN_CONTAINER_READ_LENGTH = 9

BILL_OF_LADING_LABELS = re.compile(
    r"bill\s+of\s+lading(?:\s*(?:no\.?|number))?|\bb\s*/\s*l\b(?:\s*(?:no\.?|number))?|\bbl\s*(?:no\.?|number)?"
    r"|\bhbl\b(?:\s*(?:no\.?|number))?|\bmbl\b(?:\s*(?:no\.?|number))?"
    r"|رقم\s*(?:ال)?بوليص[ةه]\s*الشحن|رقم\s*(?:ال)?بوليص[ةه]|(?:ال)?بوليص[ةه]",
    re.I,
)
CONTAINER_LABELS = re.compile(r"\bcontainer(?:\s*(?:no\.?|number))?\b|\bcntr\b|رقم\s*الحاوي[ةه]", re.I)
# Labels of the other shipment and document references. A value nearer to one of these is not a B/L.
OTHER_REFERENCE_LABELS = re.compile(
    r"\bvoyage\b|رقم\s*الرحل[ةه]|\bbooking\b|رقم\s*الحجز|\binvoice\b|\binv\b|مطالب[ةه]|رقم\s*الفاتور[ةه]"
    r"|\bvat\b|\btax\b|\btrn\b|التسجيل\s*الضريبي|\bvessel\b|الباخرة|\barrival\b|الوصول|ميناء|\bport\b",
    re.I,
)
_VALUE_TOKEN = re.compile(r"[A-Z0-9][A-Z0-9\-]{4,19}")
_DATE = re.compile(r"^\d{2}-\d{2}-\d{4}$")


def canonical(reference: str) -> str:
    """Upper-case alphanumerics only, with OCR-confused letters read as their digits. Used for comparison only."""
    return re.sub(r"[^A-Z0-9]", "", reference.upper()).translate(_OCR_DIGIT_LOOKALIKES)


def is_container_reference(candidate: str, containers: Iterable[str]) -> bool:
    """True when the candidate is one of the containers, or a read of one: OCR lookalikes, separators,
    a missing final check digit or truncation, or one character duplicated or dropped."""
    value = canonical(candidate)
    if len(value) < _MIN_CONTAINER_READ_LENGTH:
        return False
    for container in containers:
        reference = canonical(container)
        if not reference:
            continue
        if value == reference:
            return True
        if len(value) >= len(reference) - 2 and reference.startswith(value):
            return True
        if len(value) == len(reference) - 1 and any(reference[:i] + reference[i + 1:] == value for i in range(len(reference))):
            return True
        if len(value) == len(reference) + 1 and any(value[:i] + value[i + 1:] == reference for i in range(len(value))):
            return True
    return False


def same_reference_read(candidate: str, reference: Optional[str]) -> bool:
    """True when two reads of one reference differ only in OCR lookalikes, separators or a truncation."""
    if not reference:
        return False
    return canonical(candidate) == canonical(reference) or is_container_reference(candidate, [reference])


# A colon binds a value to the label on its other side, in either direction: "VALUE : LABEL" (Arabic RTL
# reading) and "LABEL : VALUE" (English LTR reading). Spaces alone only hint at it.
_COLON_BOND = re.compile(r"\s*[:：]\s*")
_SPACE_BOND = re.compile(r"[\s\-–—.,/|]*")


def _bonded(token_span: Tuple[int, int], label_span: Tuple[int, int], upper: str, bond: re.Pattern) -> bool:
    """True when nothing but the given separator sits between the value and the label, on either side."""
    if label_span[1] <= token_span[0]:
        return bond.fullmatch(upper[label_span[1]:token_span[0]]) is not None
    if token_span[1] <= label_span[0]:
        return bond.fullmatch(upper[token_span[1]:label_span[0]]) is not None
    return False


def _owning_label(token_span: Tuple[int, int], labels: List[Tuple[int, int]], upper: str) -> Optional[Tuple[int, int]]:
    """The label a value belongs to. A colon bond decides: a value colon-bonded to two labels is ambiguous and
    belongs to neither. Without a colon bond, a single space-bonded label may own it. Distance alone never
    decides, so a value between two labels that are not bonded to it stays unowned."""
    colon = [span for span in labels if _bonded(token_span, span, upper, _COLON_BOND)]
    if len(colon) == 1:
        return colon[0]
    if colon:
        return None
    space = [span for span in labels if _bonded(token_span, span, upper, _SPACE_BOND)]
    return space[0] if len(space) == 1 else None


def _labelled_candidates(line: str, label: re.Pattern) -> List[Tuple[int, str]]:
    """(position in the line, token) for every value token that the label owns, in reading order."""
    upper = line.upper()
    own_spans = [match.span() for match in label.finditer(upper)]
    if not own_spans:
        return []
    all_labels = [match.span() for pattern in (CONTAINER_LABELS, BILL_OF_LADING_LABELS, OTHER_REFERENCE_LABELS)
                  for match in pattern.finditer(upper)]
    found: List[Tuple[int, str]] = []
    for token_match in _VALUE_TOKEN.finditer(upper):
        token = token_match.group(0)
        if _DATE.match(token) or "-" in token:
            continue
        token_span = token_match.span()
        owner = _owning_label(token_span, all_labels, upper)
        if owner is None or owner not in own_spans:
            continue
        found.append((token_match.start(), token))
    return found


def _gap(token_span: Tuple[int, int], label_span: Tuple[int, int]) -> int:
    if token_span[1] <= label_span[0]:
        return label_span[0] - token_span[1]
    if label_span[1] <= token_span[0]:
        return token_span[0] - label_span[1]
    return 0


def labelled_reference(lines: Sequence[str], label: re.Pattern, containers: Sequence[str] = (), min_length: int = 6,
                       shape: Optional[re.Pattern] = None) -> Optional[str]:
    """The value printed next to its own label. Digits-only values are allowed only here, because a label
    is the evidence that a number is a B/L. Container reads are excluded from the result."""
    for line in lines:
        for _, token in _labelled_candidates(line, label):
            if len(token) < min_length or not re.search(r"\d", token):
                continue
            if shape is not None and not shape.fullmatch(token):
                continue
            if is_container_reference(token, containers):
                continue
            return token
    return None


def labelled_bill_of_lading(lines: Sequence[str], containers: Sequence[str] = ()) -> Optional[str]:
    return labelled_reference(lines, BILL_OF_LADING_LABELS, containers, min_length=6)


def labelled_container(lines: Sequence[str]) -> Optional[str]:
    return labelled_reference(lines, CONTAINER_LABELS, (), min_length=10, shape=re.compile(r"[A-Z0-9]{10,12}"))


def reject_container_bill_of_lading(document: Dict[str, Any], evidence_lines: Optional[Sequence[str]] = None,
                                    fallback: Optional[str] = None, extra_containers: Sequence[str] = ()) -> bool:
    """Never keep a B/L that is a read of a container. Recovery order: the printed label in the page
    evidence, then an independently supported fallback (the AI's B/L), then empty. Returns True when changed."""
    containers = [value for value in [document.get("container_number"), *extra_containers] if value]
    bill = document.get("bill_of_lading")
    if not bill or not containers or not is_container_reference(bill, containers):
        return False
    replacement = None
    if evidence_lines:
        replacement = labelled_bill_of_lading(evidence_lines, containers)
    if not replacement and fallback and not is_container_reference(fallback, containers):
        replacement = fallback
    document["bill_of_lading"] = replacement
    if not replacement:
        document["warnings"] = list(document.get("warnings") or []) + [
            "The B/L read from the page matches the container number; enter the B/L from the document."
        ]
    return True


def other_labelled_references(lines: Sequence[str]) -> set:
    """Values that a label of another reference owns: container, voyage, booking, invoice, tax, vessel, port and
    arrival labels. They are never a B/L, whatever their shape."""
    owned = set()
    for line in lines:
        upper = line.upper()
        other = [match.span() for pattern in (CONTAINER_LABELS, OTHER_REFERENCE_LABELS) for match in pattern.finditer(upper)]
        if not other:
            continue
        labels = [match.span() for pattern in (CONTAINER_LABELS, BILL_OF_LADING_LABELS, OTHER_REFERENCE_LABELS)
                  for match in pattern.finditer(upper)]
        for token_match in _VALUE_TOKEN.finditer(upper):
            owner = _owning_label(token_match.span(), labels, upper)
            if owner is not None and owner in other:
                owned.add(token_match.group(0))
    return owned
