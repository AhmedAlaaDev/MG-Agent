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


EVIDENCE_KEY = "_shipment_evidence"
BILL_OF_LADING_MISMATCH_WARNING = (
    "The B/L read from the page was a container or another reference and has been left empty."
)
BILL_OF_LADING_UNVERIFIED_WARNING = (
    "The AI reading of the B/L could not be checked against the document text, so it has been left empty."
)
CONTAINER_MISMATCH_WARNING = "The container read from the page was a B/L and has been left empty."
REFERENCE_CODE_MISMATCH = "bl_mismatch"
REFERENCE_CODE_UNVERIFIED = "bl_unverified"
REFERENCE_CODE_CONTAINER = "container_mismatch"


def container_shaped(token: str) -> bool:
    """A complete or truncated container read: four owner characters, then six to eight digits once OCR is undone."""
    if not re.fullmatch(r"[A-Z0-9]{10,12}", token) or not re.search(r"[A-Z]", token[:4]):
        return False
    return re.fullmatch(r"\d{6,8}", canonical(token[4:])) is not None


def shipment_evidence(lines: Sequence[str]) -> Dict[str, Any]:
    """The printed evidence of one document: every container it shows, every value owned by another field, its
    labelled B/L and its own text. Kept per document, so one invoice's evidence never reaches another."""
    bill_owned = bill_owned_values(lines)
    containers: List[str] = []
    for line in lines:
        for _, token in _labelled_candidates(line, CONTAINER_LABELS):
            if len(token) >= 10 and token not in containers and token not in bill_owned:
                containers.append(token)
    other = other_labelled_references(lines)
    text = "\n".join(lines).upper()
    for token in re.findall(r"\b[A-Z0-9]{10,12}\b", text):
        if container_shaped(token) and token not in other and token not in bill_owned and token not in containers:
            containers.append(token)
    return {
        "containers": containers,
        "other": sorted(other),
        "bill_owned": sorted(bill_owned),
        "labelled_bl": labelled_bill_of_lading(lines, containers),
        "text": text,
        "verified": True,
    }


def bill_owned_values(lines: Sequence[str]) -> set:
    """Values explicitly labelled as a Bill of Lading. Their shape never makes them a container."""
    return {token for line in lines for _, token in _labelled_candidates(line, BILL_OF_LADING_LABELS)}


def ensure_warning_lists(document: Dict[str, Any]) -> Dict[str, Any]:
    """Every reviewed document carries warnings and reference_warnings as arrays, even when none were found.

    A missing or null value (a legacy or partial producer) becomes an empty array, so no later step needs to check.
    """
    document["warnings"] = list(document.get("warnings") or [])
    document["reference_warnings"] = list(document.get("reference_warnings") or [])
    return document


def add_reference_warning(document: Dict[str, Any], code: str, message: str) -> None:
    """A shipment-reference warning: a stable code for the interface, and the same text for the record."""
    warnings = list(document.get("warnings") or [])
    references = list(document.get("reference_warnings") or [])
    if message not in warnings:
        warnings.append(message)
    if not any(item.get("message") == message for item in references):
        references.append({"code": code, "message": message})
    document["warnings"] = warnings
    document["reference_warnings"] = references


def boundary_evidence(printed_text: str) -> Dict[str, Any]:
    """Evidence for a document built by the AI boundary fallback. With no printed text there is nothing to verify
    against, so every AI reading stays unverified. Only text that was actually read counts as printed."""
    if not printed_text or not printed_text.strip():
        return {"containers": [], "other": [], "bill_owned": [], "labelled_bl": None, "text": "", "verified": False}
    return shipment_evidence(printed_text.splitlines())


def _printed(candidate: str, text: str) -> bool:
    """The candidate appears in the document's own text as a whole reference."""
    return re.search(r"(?<![A-Z0-9])" + re.escape(candidate.upper()) + r"(?![A-Z0-9])", text) is not None


def reject_container_bill_of_lading(document: Dict[str, Any], evidence_lines: Optional[Sequence[str]] = None,
                                    fallback: Optional[str] = None, extra_containers: Sequence[str] = ()) -> bool:
    """Final shipment-reference validation for one document, against its own printed evidence. It works in both
    directions: a container that the document prints as a B/L is removed, and a B/L that is a container read, a
    value owned by another field, the invoice or VAT number, or not printed in the document is not kept.
    A rejected B/L is replaced by the printed labelled B/L, then by an AI reading the document itself prints,
    otherwise it is left empty. Returns True when a reference changed."""
    evidence = shipment_evidence(evidence_lines) if evidence_lines else document.get(EVIDENCE_KEY)
    changed = False
    container = document.get("container_number")
    if container and evidence is not None and container.upper() in set(evidence.get("bill_owned", [])):
        document["container_number"] = None
        add_reference_warning(document, REFERENCE_CODE_CONTAINER, CONTAINER_MISMATCH_WARNING)
        changed = True
    primary = [document["container_number"]] if document.get("container_number") else []
    containers = list(dict.fromkeys(primary + list((evidence or {}).get("containers", [])) + list(extra_containers)))
    bill = document.get("bill_of_lading")
    if evidence is None:
        # No printed text to check against: only the container test applies.
        if not bill or not containers or not is_container_reference(bill, containers):
            return changed
        replacement = fallback if fallback and not is_container_reference(fallback, containers) else None
        document["bill_of_lading"] = replacement
        if replacement is None:
            add_reference_warning(document, REFERENCE_CODE_MISMATCH, BILL_OF_LADING_MISMATCH_WARNING)
        return True
    reference_values = [str(value).upper() for value in (document.get("document_reference"), document.get("vendor_vat_number")) if value]

    def acceptable(candidate: Optional[str]) -> bool:
        if not candidate:
            return False
        upper = candidate.upper()
        if upper in evidence["other"] or upper in reference_values:
            return False
        if is_container_reference(candidate, containers):
            return False
        return _printed(candidate, evidence["text"])

    if acceptable(bill):
        return changed
    replacement = next((value for value in (evidence.get("labelled_bl"), fallback) if acceptable(value)), None)
    if bill is None and replacement is None:
        return changed
    document["bill_of_lading"] = replacement
    if replacement is None and bill:
        if _printed(bill, evidence["text"]):
            add_reference_warning(document, REFERENCE_CODE_MISMATCH, BILL_OF_LADING_MISMATCH_WARNING)
        else:
            add_reference_warning(document, REFERENCE_CODE_UNVERIFIED, BILL_OF_LADING_UNVERIFIED_WARNING)
    return True


def finalize_shipment_references(document: Dict[str, Any]) -> bool:
    """The last step before operation matching and the payload: validate, then drop the internal evidence so it
    never reaches a response."""
    changed = reject_container_bill_of_lading(document)
    document.pop(EVIDENCE_KEY, None)
    return changed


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
