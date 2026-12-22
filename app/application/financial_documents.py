"""Split an extracted PDF into financial documents and resolve their payable totals.

Deterministic, text-based and dry-run only: nothing here posts to Dataverse.
Money values are ``Decimal`` internally and serialised as strings so the
printed amounts survive JSON without binary floating-point drift.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from app.application.shipment_references import (
    is_container_reference,
    labelled_bill_of_lading,
    add_reference_warning,
    bill_owned_values,
    ensure_warning_lists,
    labelled_container,
    other_labelled_references,
    EVIDENCE_KEY,
    reject_container_bill_of_lading,
    same_reference_read,
    shipment_evidence,
)

SHIPMENT_CONFIRM_WARNING = "Confirm the shipment references before submission."

PAYABLE_LABELS: Tuple[str, ...] = (
    "TOTAL AMOUNT DUE",
    "AMOUNT DUE",
    "GRAND TOTAL",
    "TOTAL PAYABLE",
    "BALANCE DUE",
    "INVOICE TOTAL",
    "NET PAYABLE",
    "TOTAL TO PAY",
)

_PAGE_RE = re.compile(r"^---\s*PAGE\s+(\d+)\s*---\s*$", re.I | re.M)
_AMOUNT = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_CUR = r"[A-Z]{3}"
_REFERENCE_RE = re.compile(
    r"\b(CLAIM\s+NO|CREDIT\s+NOTE\s+NO|DEBIT\s+NOTE\s+NO|INVOICE\s+NO|INVOICE\s+NUMBER)\.?\s*[:#]?\s*"
    r"([A-Z0-9][A-Z0-9/\-]{3,})",
    re.I,
)
_TITLE_RE = re.compile(
    r"^\s*((?:[A-Za-z]+\s+)?(?:Claim|Invoice|Credit\s+Note|Debit\s+Note))\b(?:\s+DUE\s+DATE.*)?$",
    re.I,
)
_DATE = r"\d{1,2}[ -][A-Za-z]{3}[ -]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}"
_CONTAINER_RE = re.compile(r"\b([A-Z]{4}\d{7})\b")
_SACO_REFERENCE_RE = re.compile(r"\b(INV-\d{4}-\d{1,8})\b", re.I)
_SACO_MONEY_RE = re.compile(rf"\b({_AMOUNT})\b")
# DESCRIPTION BASIS RATE CUR EXTENDED EXCHANGE VAT% AMOUNT-IN-INVOICE-CURRENCY
_CHARGE_RE = re.compile(
    rf"^(?P<desc>.+?)\s+(?P<basis>\d+(?:\.\d+)?)\s+(?P<rate>{_AMOUNT})\s+(?P<cur>{_CUR})\s+"
    rf"(?P<ext>{_AMOUNT})\s+(?P<xr>\d+(?:\.\d+)?)\s+(?P<vat>\d+(?:\.\d+)?)%\s+(?P<amt>{_AMOUNT})\s*$"
)


def to_decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def money_str(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return str(value.quantize(Decimal("0.01")))


def split_pages(raw_text: str) -> List[Tuple[int, str]]:
    """Return ``(page_number, text)``; keeps the visual-order block when present."""
    text = raw_text or ""
    markers = list(_PAGE_RE.finditer(text))
    if markers:
        pages = []
        for index, marker in enumerate(markers):
            end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
            pages.append((int(marker.group(1)), text[marker.end():end]))
    elif "\f" in text:
        pages = [(i + 1, chunk) for i, chunk in enumerate(text.split("\f")) if chunk.strip()]
    else:
        pages = [(1, text)]
    return [(number, _visual_block(body)) for number, body in _one_body_per_page(pages)]


def _one_body_per_page(pages: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
    """A page read twice (its native text layer, then OCR) is one page: keep the first read, in page order.

    Mixed PDFs list the native text of their text pages first and the OCR of every page after it.
    Treating both as pages made one invoice appear twice, the second time with misread OCR totals.
    """
    first_read: Dict[int, str] = {}
    for number, body in pages:
        first_read.setdefault(number, body)
    return sorted(first_read.items())


def _visual_block(body: str) -> str:
    if "[VISUAL WORD ORDER]" not in body:
        return body
    after = body.split("[VISUAL WORD ORDER]", 1)[1]
    return after.split("[BLOCK ORDER]", 1)[0]


def _lines(text: str) -> List[str]:
    return [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]


def _page_reference(lines: List[str]) -> Tuple[Optional[str], Optional[str]]:
    for line in lines[:15]:
        match = _REFERENCE_RE.search(line)
        if match:
            return match.group(2).upper(), re.sub(r"\s+", " ", match.group(1)).upper()
        saco_reference = _SACO_REFERENCE_RE.search(line)
        if saco_reference:
            return saco_reference.group(1).upper(), "INVOICE"
    return None, None


def split_documents(raw_text: str) -> List[Dict[str, Any]]:
    """Group pages into documents. A new document starts only on a new reference."""
    documents: List[Dict[str, Any]] = []
    for number, body in split_pages(raw_text):
        lines = _lines(body)
        reference, label = _page_reference(lines)
        current = documents[-1] if documents else None
        if current is None or (reference and reference != current["reference"]):
            documents.append({"reference": reference, "reference_label": label, "pages": [number], "lines": lines})
        else:
            current["pages"].append(number)
            current["lines"].extend(lines)
    return documents


def resolve_payable(lines: List[str], charges: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Source-aware payable amount/currency. The last printed payable total wins."""
    label_alternatives = "|".join(re.escape(label) for label in PAYABLE_LABELS)
    payable_re = re.compile(
        rf"\b(?P<label>{label_alternatives})\b\s*[:.]?\s*(?:(?P<c1>{_CUR})\s*)?(?P<amt>{_AMOUNT})(?:\s*(?P<c2>{_CUR})\b)?",
        re.I,
    )
    found = None
    for line in lines:
        for match in payable_re.finditer(line):
            found = match
    summary_currency = None
    for line in lines:
        total_in = re.search(rf"\bTOTAL\s+IN\s+({_CUR})\b", line, re.I)
        if total_in:
            summary_currency = total_in.group(1).upper()
    column_currency = None
    for index, line in enumerate(lines):
        if re.search(r"\bAMOUNT\s+IN\b", line, re.I):
            tail = re.search(rf"\bAMOUNT\s+IN\s+({_CUR})\b", line)
            nxt = re.search(rf"\b({_CUR})\s*$", lines[index + 1]) if index + 1 < len(lines) else None
            column_currency = (tail or nxt).group(1).upper() if (tail or nxt) else column_currency

    result: Dict[str, Any] = {"payable_amount": None, "payable_currency": None, "currency_source": None, "amount_source": None}
    if found:
        result["payable_amount"] = to_decimal(found.group("amt"))
        result["amount_source"] = found.group("label").upper()
        currency = (found.group("c1") or found.group("c2") or "").upper() or None
        if currency:
            result["payable_currency"] = currency
            result["currency_source"] = found.group("label").upper()
    if not result["payable_currency"] and summary_currency:
        result["payable_currency"] = summary_currency
        result["currency_source"] = f"TOTAL IN {summary_currency}"
    if not result["payable_currency"] and column_currency:
        result["payable_currency"] = column_currency
        result["currency_source"] = f"AMOUNT IN {column_currency} column"
    if not result["payable_currency"]:
        currencies = {c.get("original_currency") for c in charges if c.get("original_currency")}
        if len(currencies) == 1:
            result["payable_currency"] = currencies.pop()
            result["currency_source"] = "reconciled-single-line-currency"
    return result


def _first(pattern: str, lines: List[str]) -> Optional[str]:
    regex = re.compile(pattern, re.I)
    for line in lines:
        match = regex.search(line)
        if match:
            return match.group(1).strip()
    return None


def _bill_of_lading(lines: List[str]) -> Optional[str]:
    inline = _first(r"\bB/?L\s*(?:NO\.?|NUMBER)?\s*[:#]\s*([A-Z0-9][A-Z0-9\-]{5,})", lines)
    if inline:
        return inline.upper()
    for index, line in enumerate(lines):
        if re.search(r"BILL\s+OF\s+LADING\s+NO", line, re.I):
            for candidate in lines[index + 1:index + 4]:
                tokens = candidate.split(" ")
                last = tokens[-1]
                if len(tokens) > 1 and re.fullmatch(r"[A-Z0-9]{6,}", last) and re.search(r"\d", last):
                    return last
    return None


def _document_type(title: Optional[str], reference_label: Optional[str]) -> str:
    text = f"{title or ''} {reference_label or ''}".upper()
    if "CREDIT NOTE" in text:
        return "credit_note"
    if "CLAIM" in text:
        return "claim"
    if "INVOICE" in text or "DEBIT NOTE" in text:
        return "vendor_invoice"
    return "other"


def _charges(lines: List[str]) -> List[Dict[str, Any]]:
    charges = []
    for line in lines:
        match = _CHARGE_RE.match(line)
        if not match or re.match(r"^(SUB-?TOTAL|VAT|TOTAL|AMOUNT)", match.group("desc"), re.I):
            continue
        charges.append({
            "description": match.group("desc").strip(),
            "quantity": match.group("basis"),
            "original_amount": money_str(to_decimal(match.group("ext"))),
            "original_currency": match.group("cur").upper(),
            "exchange_rate": match.group("xr"),
            "tax_rate": match.group("vat"),
            "payable_currency_amount": money_str(to_decimal(match.group("amt"))),
            "tax_amount": None,
        })
    return charges


def _sum_trailing(lines: List[str], label: str) -> Optional[Decimal]:
    total = None
    for line in lines:
        if re.match(label, line, re.I):
            amount = re.search(rf"({_AMOUNT})\s*$", line)
            if amount:
                total = (total or Decimal("0")) + to_decimal(amount.group(1))
    return total


def _saco_currency(lines: List[str], joined: str) -> Optional[str]:
    for line in lines:
        match = re.search(r"\b(EGP|EUR|USD|GBP|AED|SAR)\b", line, re.I)
        if match:
            return match.group(1).upper()
    if re.search(r"\bEUROS?\b", joined, re.I):
        return "EUR"
    if re.search(r"\bEGYPTIAN\s+POUNDS?\b", joined, re.I):
        return "EGP"
    return None


def _saco_charge(line: str, currency: Optional[str]) -> Optional[Dict[str, Any]]:
    currency_match = re.search(r"\b(EGP|EUR|USD|GBP|AED|SAR)\b", line, re.I)
    storage = bool(re.search(r"\bSTORAGE\b", line, re.I))
    amounts = list(_SACO_MONEY_RE.finditer(line))
    if not amounts or (not currency_match and not (currency and storage)):
        return None
    amount = to_decimal(max(amounts, key=lambda match: len(match.group(1))).group(1))
    description = _saco_charge_description(line, currency_match, storage)
    charge_currency = currency_match.group(1).upper() if currency_match else currency
    if amount is None or not description or not charge_currency:
        return None
    return {
        "description": description, "quantity": "1",
        "original_amount": money_str(amount), "original_currency": charge_currency,
        "exchange_rate": None, "tax_rate": None,
        "payable_currency_amount": money_str(amount), "tax_amount": None,
    }


def _saco_charge_description(line: str, currency_match, storage: bool) -> str:
    description = line
    if currency_match:
        description = line[:currency_match.start()] + " " + line[currency_match.end():]
    description = _SACO_MONEY_RE.sub(" ", description)
    description = re.sub(r"\b\d+\b", " ", description)
    description = re.sub(r"[^\w\u0600-\u06FF]+", " ", description).strip()
    if not description and storage:
        return "Storage"
    return "" if re.search(r"\b(?:TOTAL|VAT|TAX|SUBTOTAL|AMOUNT)\b", description, re.I) else description


def _saco_charges(lines: List[str], currency: Optional[str]) -> Tuple[List[Dict[str, Any]], List[int]]:
    charges: List[Dict[str, Any]] = []
    indices: List[int] = []
    for index, line in enumerate(lines):
        charge = _saco_charge(line, currency)
        if charge and charge not in charges:
            charges.append(charge)
            indices.append(index)
    if not charges and currency:
        storage_index = next((i for i, line in enumerate(lines) if re.search(r"\bSTORAGE\b", line, re.I)), None)
        if storage_index is not None:
            charges, indices = _saco_storage_charge(lines, storage_index, currency)
    return charges, indices


def _saco_storage_charge(lines: List[str], storage_index: int, currency: str) -> Tuple[List[Dict[str, Any]], List[int]]:
    for index, line in enumerate(lines[storage_index + 1:storage_index + 8], start=storage_index + 1):
        amounts = list(_SACO_MONEY_RE.finditer(line))
        amount = to_decimal(max(amounts, key=lambda match: len(match.group(1))).group(1)) if amounts else None
        if amount is not None:
            return ([{
                "description": "Storage", "quantity": "1", "original_amount": money_str(amount),
                "original_currency": currency, "exchange_rate": None, "tax_rate": None,
                "payable_currency_amount": money_str(amount), "tax_amount": None,
            }], [index])
    return [], []


def _saco_totals(lines: List[str], charge_indices: List[int], charges: List[Dict[str, Any]]) -> Tuple[Decimal, Decimal, Decimal]:
    start = max(charge_indices, default=-1) + 1
    values: List[Decimal] = []
    for line in lines[start:]:
        amounts = list(_SACO_MONEY_RE.finditer(line))
        amount = to_decimal(max(amounts, key=lambda match: len(match.group(1))).group(1)) if amounts else None
        if amount is not None and amount not in values:
            values.append(amount)
    values = values[-3:]
    line_total = sum((to_decimal(charge["payable_currency_amount"]) or Decimal("0") for charge in charges), Decimal("0"))
    subtotal = values[0] if len(values) == 3 else (line_total or (values[0] if values else Decimal("0")))
    tax = values[-2] if len(values) >= 2 else Decimal("0")
    payable = values[-1] if len(values) == 3 else subtotal + tax
    return subtotal, tax, payable


def _saco_container(joined: str, owned_as_bl: frozenset = frozenset()) -> Optional[str]:
    for token in re.findall(r"\b[A-Z]{4}[A-Z0-9]{6,8}\b", joined.upper()):
        if token in owned_as_bl:
            continue  # a value labelled as a B/L is never a container, whatever its shape
        suffix = token[4:].translate(str.maketrans({"S": "5", "O": "0", "I": "1"}))
        variants = [suffix]
        if len(suffix) == 8:
            variants.extend(suffix[:i] + suffix[i + 1:] for i in range(1, 8) if suffix[i] == suffix[i - 1])
        if any(re.fullmatch(r"\d{7}", variant) for variant in variants):
            return token[:4] + next(variant for variant in variants if re.fullmatch(r"\d{7}", variant))
    return None


def _saco_bill_of_lading(joined: str, container: Optional[str], owned_elsewhere: frozenset = frozenset()) -> Optional[str]:
    """Unlabelled fallback: an alphanumeric reference that is not a container read, complete or truncated, and
    not a value another label owns (voyage, booking, invoice)."""
    containers = [container] if container else []
    for token in re.findall(r"\b[A-Z]{4,}[A-Z0-9]*\d{6,}\b", joined.upper()):
        if token in owned_elsewhere:
            continue
        if not _is_saco_container_token(token) and not is_container_reference(token, containers):
            return token
    return None


def _is_saco_container_token(token: str) -> bool:
    """A container read: four owner characters, then six to eight digits once OCR is undone. Covers the
    complete number, a truncated one missing its check digit, and one with a character duplicated."""
    if not re.fullmatch(r"[A-Z0-9]{10,12}", token) or not re.search(r"[A-Z]", token[:4]):
        return False
    suffix = token[4:].translate(str.maketrans({"S": "5", "O": "0", "I": "1", "B": "8", "Z": "2"}))
    return re.fullmatch(r"\d{6,8}", suffix) is not None


def _saco_shipment_references(lines: List[str], owned_elsewhere: frozenset = frozenset(),
                              bill_owned: frozenset = frozenset()) -> Tuple[Optional[str], Optional[str]]:
    """Container and B/L from the printed line that carries the arrival date.

    The container is printed first and the B/L last. The booking number sits on the next line and looks
    like a container, so it must not be searched for anywhere else on the page. OCR garbles the Arabic
    labels and the colons, so only the reference tokens are used.
    """
    for line in lines:
        if not re.search(r"\b\d{2}-\d{2}-\d{4}\b", line):
            continue
        tokens = [
            token for token in re.findall(r"[A-Z0-9]{8,}", line.upper())
            if re.search(r"[A-Z]", token) and re.search(r"\d", token)
        ]
        if len(tokens) < 2:
            continue
        container_tokens = [token for token in tokens if token not in bill_owned]
        if not container_tokens:
            continue
        # OCR reads the O of an owner code as a zero.
        container = _saco_container(container_tokens[0][:4].translate(str.maketrans("0158", "OISB")) + container_tokens[0][4:])
        # A positional token is a B/L only when no other field owns it: not a booking, voyage, invoice or
        # another container, and not a read of this container.
        bill_of_lading = next(
            (
                token for token in reversed(tokens[1:])
                if token not in owned_elsewhere
                and not _is_saco_container_token(token)
                and not same_reference_read(token, container)
            ),
            None,
        )
        if container and bill_of_lading:
            return container, bill_of_lading
    return None, None


def _saco_identity(raw: Dict[str, Any], joined: str) -> Dict[str, Any]:
    lines = raw["lines"]
    reference = raw.get("reference") or _SACO_REFERENCE_RE.search(joined)
    # The tax registration shares its line with the invoice date; OCR can glue digits onto the
    # phone number above it, so a 9-digit number elsewhere is only a fallback.
    dated_lines = "\n".join(line for line in lines if re.search(r"\b\d{2}-\d{2}-\d{4}\b", line))
    tax = re.search(r"\b(\d{9})\b", dated_lines) or re.search(r"\b(\d{9})\b", joined)
    registration_line = next((line for line in lines if tax and tax.group(1) in line), "")
    date = re.search(r"\b(\d{2}-\d{2}-\d{4})\b", registration_line)
    # Every reference owned by another field (booking, voyage, invoice, a further container) is excluded from every
    # B/L source below, so no positional or fallback reading can take it.
    owned_elsewhere = frozenset(other_labelled_references(lines))
    bill_owned = frozenset(bill_owned_values(lines))
    printed_container, printed_bill_of_lading = _saco_shipment_references(lines, owned_elsewhere, bill_owned)
    # A labelled value is the strongest evidence; the positional reading of the arrival-date line is the fallback.
    container = labelled_container(lines) or printed_container or _saco_container(joined, bill_owned)
    containers = [container] if container else []
    bill_of_lading = (
        labelled_bill_of_lading(lines, containers)
        or printed_bill_of_lading
        or _saco_bill_of_lading(joined, container, owned_elsewhere)
    )
    if bill_of_lading and (bill_of_lading in owned_elsewhere or is_container_reference(bill_of_lading, containers)):
        bill_of_lading = None
    return {
        "document_reference": reference.upper() if isinstance(reference, str) else reference.group(1).upper() if reference else None,
        "reference_label": "INVOICE NO",
        "document_type": "vendor_invoice",
        "document_type_label": "Invoice",
        "vendor_name": "Saco Shipping Egypt",
        "vendor_vat_number": tax.group(1) if tax else None,
        "invoice_date": date.group(1) if date else None,
        "due_date": None,
        "bill_of_lading": bill_of_lading,
        "container_number": container,
    }


def _saco_amount_fields(currency: Optional[str], charges: List[Dict[str, Any]], totals: Tuple[Decimal, Decimal, Decimal]) -> Dict[str, Any]:
    subtotal, tax, payable = totals
    rate = (tax / subtotal * 100).quantize(Decimal("0.01")) if subtotal else Decimal("0")
    for charge in charges:
        charge["tax_rate"] = str(rate)
    return {
        "payable_amount": money_str(payable),
        "payable_currency": currency,
        "currency_source": "printed charge currency and amount-in-words total" if currency else None,
        "amount_source": "printed final total",
        "subtotal": money_str(subtotal),
        "tax_amount": money_str(tax),
        "calculated_total": money_str(subtotal + tax),
        "charges": charges,
    }


def _saco_document(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    lines = raw["lines"]
    joined = "\n".join(lines)
    recognized = re.search(r"SACO\s+SHIPPING\s+EGYPT", joined, re.I)
    if not recognized:
        return None
    identity = _saco_identity(raw, joined)
    identity[EVIDENCE_KEY] = shipment_evidence(lines)
    reject_container_bill_of_lading(identity)
    currency = _saco_currency(lines, joined)
    charges, charge_indices = _saco_charges(lines, currency)
    totals = _saco_totals(lines, charge_indices, charges)
    document = {
        **identity,
        **_saco_amount_fields(currency, charges, totals),
        "source_pages": raw["pages"],
        "requires_review": True,
    }
    # Warnings found during identity validation are kept; the shipment-reference prompt carries its own code.
    for warning in _saco_warnings(identity, charges):
        if warning == SHIPMENT_CONFIRM_WARNING:
            add_reference_warning(document, "shipment_references_to_confirm", warning)
        else:
            document["warnings"] = list(document.get("warnings") or []) + [warning]
    return ensure_warning_lists(document)


def _saco_warnings(identity: Dict[str, Any], charges: List[Dict[str, Any]]) -> List[str]:
    warnings = []
    if len({charge["original_currency"] for charge in charges}) > 1:
        warnings.append("Charge currencies differ; confirm the payable currency.")
    if not identity.get("vendor_vat_number"):
        warnings.append("Vendor tax registration number was not recognized.")
    if not identity.get("bill_of_lading") or not identity.get("container_number"):
        warnings.append(SHIPMENT_CONFIRM_WARNING)
    return warnings


def build_document(raw: Dict[str, Any]) -> Dict[str, Any]:
    saco_document = _saco_document(raw)
    if saco_document:
        return saco_document
    lines = raw["lines"]
    title = None
    for line in lines[:12]:
        match = _TITLE_RE.match(line)
        if match:
            title = re.sub(r"\s+", " ", match.group(1)).strip()
            break
    charges = _charges(lines)
    payable = resolve_payable(lines, charges)
    subtotal = _sum_trailing(lines, r"^SUB-?TOTAL\b")
    tax = _sum_trailing(lines, r"^VAT\s+Summary\b")
    warnings: List[str] = []
    converted = [to_decimal(c["payable_currency_amount"]) for c in charges]
    line_sum = sum(converted, Decimal("0")) if charges else None
    calculated = (line_sum + (tax or Decimal("0"))) if line_sum is not None else None
    payable_amount = payable["payable_amount"]
    if payable_amount is None:
        warnings.append("No printed payable total was found; enter it from the document.")
    if not payable["payable_currency"]:
        warnings.append("Payable currency is unresolved; confirm it from the document.")
    if calculated is not None and payable_amount is not None and calculated.quantize(Decimal("0.01")) != payable_amount.quantize(Decimal("0.01")):
        warnings.append(
            f"Charges plus tax ({money_str(calculated)}) differ from the printed payable total ({money_str(payable_amount)})."
        )
    document_type = _document_type(title, raw.get("reference_label"))
    if document_type != "vendor_invoice":
        warnings.append(f"Document is a {title or document_type}; confirm it before creating a record.")
    if not raw.get("reference"):
        warnings.append("No document reference was found.")
    vendor = next((line for line in lines if not re.fullmatch(r"(ORIGINAL|COPY)", line, re.I)), None)
    if vendor:
        vendor = re.sub(r"\s+PAGE\s+NO\.?.*$", "", vendor, flags=re.I).strip()
    document = {
        "document_reference": raw.get("reference"),
        "reference_label": raw.get("reference_label"),
        "document_type": document_type,
        "document_type_label": title,
        "vendor_name": vendor,
        "vendor_vat_number": _first(r"\b(?:VAT|TAX|TRN|REGISTRATION)[^\d]{0,30}(\d{8,15})\b", lines),
        "invoice_date": _first(rf"\b(?:ISSUE|INVOICE)\s+DATE\s*:?\s*({_DATE})", lines),
        "due_date": _first(rf"\bDUE\s+DATE\s*:?\s*({_DATE})", lines),
        "bill_of_lading": _bill_of_lading(lines),
        "container_number": next((m.group(1) for line in lines for m in [_CONTAINER_RE.search(line)] if m), None),
        "payable_amount": money_str(payable_amount),
        "payable_currency": payable["payable_currency"],
        "currency_source": payable["currency_source"],
        "amount_source": payable["amount_source"],
        "subtotal": money_str(subtotal),
        "tax_amount": money_str(tax),
        "calculated_total": money_str(calculated),
        "charges": charges,
        "source_pages": raw["pages"],
        "warnings": warnings,
        "reference_warnings": [],
        "requires_review": True,
    }
    document[EVIDENCE_KEY] = shipment_evidence(lines)
    reject_container_bill_of_lading(document)
    return document


def extract_financial_documents(raw_text: str) -> List[Dict[str, Any]]:
    """Return one reviewable document per reference found in the text."""
    docs = [build_document(raw) for raw in split_documents(raw_text)]
    return [doc for doc in docs if doc["document_reference"] or doc["payable_amount"] or doc["charges"]]


def to_invoice_payload(document: Dict[str, Any]) -> Dict[str, Any]:
    """Map a reviewed document to the payload ``/extract/invoice`` already posts.

    Cost lines are written in the payable currency with the amount printed in
    that currency, so the converted value is never recalculated.
    """
    currency = document.get("payable_currency")
    items = []
    for charge in document.get("charges") or []:
        amount = charge.get("payable_currency_amount") or charge.get("original_amount")
        items.append({
            "service_description": charge.get("description"),
            "quantity": 1,
            "unit_price": float(to_decimal(amount) or 0),
            "total_amount": float(to_decimal(amount) or 0),
            "currency": currency,
            "tax_rate": charge.get("tax_rate"),
            "original_amount": charge.get("original_amount"),
            "original_currency": charge.get("original_currency"),
            "exchange_rate": charge.get("exchange_rate"),
        })
    return {
        "document_type": document.get("document_type_label") or document.get("document_type"),
        "vendor_name": document.get("vendor_name"),
        "vendor_invoice_number": document.get("document_reference"),
        "invoice_date": document.get("invoice_date"),
        "due_date": document.get("due_date"),
        "master_bl_number": document.get("bill_of_lading"),
        "container_number": document.get("container_number"),
        "currency": currency,
        "subtotal_amount": float(to_decimal(document.get("subtotal")) or 0) if document.get("subtotal") else None,
        "tax_amount": float(to_decimal(document.get("tax_amount")) or 0) if document.get("tax_amount") else None,
        "total_amount": float(to_decimal(document.get("payable_amount")) or 0) if document.get("payable_amount") else None,
        "line_items": items,
    }


def _sum_amounts(charges: List[Dict[str, Any]], field: str) -> Optional[str]:
    amounts = [to_decimal(charge.get(field)) for charge in charges]
    if any(amount is None for amount in amounts):
        return None
    return money_str(sum(amounts, Decimal("0")))


def fill_missing_payable_currency(document: Dict[str, Any]) -> None:
    """Use the currency every charge is printed in when no payable currency was found."""
    if document.get("payable_currency"):
        return
    currencies = {str(c.get("original_currency") or "").upper() for c in document.get("charges") or []} - {""}
    currency = currencies.pop() if len(currencies) == 1 else str(document.get("ai_currency") or "").upper()
    if currency:
        document["payable_currency"] = currency
        document["currency_source"] = "currency printed on every charge"


def merge_repeated_charges(document: Dict[str, Any]) -> None:
    """Sum charges that repeat the same description into one line, in place.

    A debit note lists one OCEAN FREIGHT row per house; the operation is charged one OCEAN FREIGHT
    cost line for the whole document. The line keeps the position of its first row.
    """
    groups: Dict[Tuple[str, Optional[str], Optional[str]], List[Dict[str, Any]]] = {}
    for charge in document.get("charges") or []:
        key = (
            " ".join(str(charge.get("description") or "").split()).casefold(),
            charge.get("original_currency"),
            charge.get("tax_rate"),
        )
        groups.setdefault(key, []).append(charge)
    if all(len(rows) == 1 for rows in groups.values()):
        return
    merged: List[Dict[str, Any]] = []
    notes: List[str] = []
    for rows in groups.values():
        if len(rows) == 1:
            merged.append(rows[0])
            continue
        quantities = [to_decimal(row.get("quantity")) for row in rows]
        merged.append({
            **rows[0],
            "quantity": str(sum(quantities, Decimal("0")).normalize()) if all(q is not None for q in quantities) else "1",
            "original_amount": _sum_amounts(rows, "original_amount"),
            "payable_currency_amount": _sum_amounts(rows, "payable_currency_amount"),
            "tax_amount": _sum_amounts(rows, "tax_amount"),
        })
        notes.append(f"{len(rows)} {rows[0].get('description')} lines were added into one line of {merged[-1]['original_amount']}.")
    document["charges"] = merged
    document["warnings"] = list(document.get("warnings") or []) + notes


def document_from_invoice_result(result: Dict[str, Any], page_count: Optional[int] = None) -> Dict[str, Any]:
    """Present one AI-extracted invoice in the reviewable document shape."""
    charges = []
    for item in result.get("line_items") or []:
        amount = to_decimal(item.get("total_amount"))
        charges.append({
            "description": item.get("service_description") or "Invoice Charge",
            "quantity": str(item.get("quantity") or 1),
            "original_amount": money_str(amount),
            "original_currency": item.get("currency"),
            "exchange_rate": str(item.get("exchange_rate")) if item.get("exchange_rate") else None,
            "tax_rate": str(item.get("tax_rate")) if item.get("tax_rate") is not None else None,
            "payable_currency_amount": None,
            "tax_amount": money_str(to_decimal(item.get("tax_amount"))),
        })
    label = str(result.get("document_type") or "") or None
    return {
        "document_reference": result.get("vendor_invoice_number"),
        "reference_label": None,
        "document_type": _document_type(label, None),
        "document_type_label": label,
        "vendor_name": result.get("vendor_name"),
        "vendor_vat_number": result.get("vendor_vat_number"),
        "invoice_date": result.get("invoice_date"),
        "due_date": result.get("due_date"),
        "bill_of_lading": result.get("house_bl_number") or result.get("master_bl_number"),
        "container_number": result.get("container_number"),
        "payable_amount": money_str(to_decimal(result.get("total_amount"))),
        "payable_currency": None,
        "currency_source": None,
        "amount_source": "AI total_amount",
        "subtotal": money_str(to_decimal(result.get("subtotal_amount"))),
        "tax_amount": money_str(to_decimal(result.get("tax_amount"))),
        "calculated_total": None,
        "charges": charges,
        "source_pages": list(range(1, (page_count or 1) + 1)),
        "warnings": [
            "AI extraction: confirm the payable currency from the printed total.",
        ],
        "reference_warnings": [],
        "requires_review": True,
        "ai_currency": result.get("currency"),
    }
