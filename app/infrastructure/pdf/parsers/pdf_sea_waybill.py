"""
Direct parser for Arkas / ONE / COSCO-style consolidation sea waybills.

These B/Ls reference cargo on an attached list (page 2+ may be image-only).
When the LLM returns malformed JSON, regex extraction still yields a master record.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

_MBL_RE = re.compile(r"\b(IST\d{9,12}|NSA\d{9,12}|ARK[A-Z]?\d{8,12}|COSU\d{9,12})\b", re.I)
_CONTAINER_RE = re.compile(r"\b([A-Z]{4})\s*(\d{6,7})\b")
_TOTAL_RE = re.compile(
    r"TOTAL\s*:\s*(\d+)\s+PALLET.*?GW:\s*([\d,.\s]+)",
    re.I | re.S,
)
_COSCO_TOTAL_RE = re.compile(
    r"\bN/M\s+(\d+)\s+(.+?)\s+([\d,.\s]+)\s*KGS?\s+([\d,.\s]+)\s*CBM",
    re.I | re.S,
)
_ACID_RE = re.compile(r"ACID\s*:?\s*(\d{10,25})", re.I)
_IMPORTER_TAX_RE = re.compile(
    r"(?:IMPORTER\s+TAX(?:ATION)?\s+(?:NUMBER|ID)|IMP\s+VAT\s*#?)\s*:?\s*(\d{6,15})",
    re.I,
)
# Container summary line: "FFAU8133358 /CU090772 / 362 PACKAGES /FCL/FCL /40HQ/25246.200KGS;63.7080CBM".
# It carries the true totals and seal; the first goods line does not.
_SUMMARY_RE = re.compile(
    r"(?P<container>[A-Z]{4}\d{6,7})\s*/\s*(?P<seal>[A-Z0-9]{4,12})\s*/\s*"
    r"(?P<packages>\d+)\s+(?P<unit>PACKAGES?|PALLETS?|CARTONS?|BOXES?)\s*/\s*(?:FCL|LCL)\b"
    r"[^\n]*?/\s*(?P<gross>[\d.,]+)\s*KGS?\s*;?\s*(?P<volume>[\d.,]+)\s*CBM\b",
    re.I,
)
_CONTAINER_TYPE_BY_CODE = {"40HQ": "40HC", "40HC": "40HC", "40GP": "40GP", "45HQ": "45HC"}
_MONTHS = {
    "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04", "MAY": "05", "JUN": "06",
    "JUL": "07", "AUG": "08", "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12",
}
_EXPORTER_RE = re.compile(r"EXPORTER\s+NUMBER\s*:?\s*(\d{6,15})", re.I)
_VESSEL_VOYAGE_INLINE_RE = re.compile(
    r"\b([A-Z][A-Z0-9 ]{2,30}?)\s+([A-Z]{2,3}\d{2}[A-Z0-9]{2,6})\b",
)
_CONSOLIDATION_ROUTE_RE = re.compile(
    r"CONSOLIDATION\s+CARGO\s+ON\s+CARRIAGE\s+FROM\s+([^\n]+)",
    re.I,
)
_VESSEL_LINE_RE = re.compile(
    r"VESSEL\s*:\s*([A-Z][A-Z0-9 ]+?)\s*/\s*([A-Z0-9]{4,12})\b",
    re.I,
)
_CONTAINER_CARGO_RE = re.compile(
    r"[A-Z]{4}\s*\d{6,7}\s+(\d+)\s+(BOXES?|PALLETS?|CARTONS?)\s+(.+?)\s+GW\s*:\s*([\d,.\s]+)",
    re.I,
)
_SHIPPER_BLOCK_START_RE = re.compile(r"^S/\s+([^\n]+)", re.I | re.M)
_BAD_VESSEL_RE = re.compile(
    r"^(?:ZERO|FCL|LCL|FREE|PREPAID|COLLECT|NON[- ]NEG)",
    re.I,
)


def is_consolidation_sea_waybill(text: str) -> bool:
    if not text or not text.strip():
        return False
    upper = text.upper()
    sea_waybill = bool(
        re.search(r"NON[- ]NEGOTIABLE\s+SEA\s+WAY\s*BILL", upper)
        or re.search(r"SEA\s+WAY\s*BILL\s+OF\s+LADING", upper)
        or re.search(r"\bSEA\s+WAYBILL\b", upper)
    )
    consolidation = (
        "CONSOLIDATION CARGO" in upper
        or "CONSOLIDATED CARGO" in upper
        or "AS PER ATTACHED LIST" in upper
        or "TO BE CONTINUED ON ATTACHED LIST" in upper
    )
    arkas = "ARKAS" in upper and _MBL_RE.search(text)
    return (sea_waybill and consolidation) or (arkas and consolidation)


def _block_order_section(text: str) -> str:
    m = re.search(r"\[BLOCK ORDER\]\s*(.*)", text, re.I | re.S)
    return m.group(1) if m else text


def _visual_section(text: str) -> str:
    m = re.search(r"\[VISUAL WORD ORDER\]\s*(.*?)(?:\[BLOCK ORDER\]|\Z)", text, re.I | re.S)
    return m.group(1) if m else text


def _extract_master_bl(text: str) -> Optional[str]:
    block = _block_order_section(text)
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    if lines and _MBL_RE.fullmatch(lines[0]):
        return lines[0].upper()
    m = _MBL_RE.search(text)
    return m.group(1).upper() if m else None


def _extract_shipper(text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    block = _block_order_section(text)
    cosco = re.search(
        r"1\.\s*Shipper[^\n]*\n(?P<body>.*?)(?:\nSea\s+Waybill\s+No\.|\nBooking\s+No\.|\nExport\s+References|\n2\.\s*Consignee)",
        block,
        re.I | re.S,
    )
    if cosco:
        shipper_lines = [
            ln.strip()
            for ln in cosco.group("body").splitlines()
            if ln.strip()
            and not re.search(r"^(Booking\s+No\.|Sea\s+Waybill\s+No\.|Export\s+References)$", ln, re.I)
        ]
        if shipper_lines:
            name_lines: List[str] = []
            address_lines: List[str] = []
            for ln in shipper_lines:
                upper = ln.upper()
                if not address_lines and (
                    "LTD" in upper
                    or "LIMITED" in upper
                    or len(name_lines) < 2 and not re.search(r"\d", ln)
                ):
                    name_lines.append(ln)
                else:
                    address_lines.append(ln)
            name = re.sub(r"\s+", " ", " ".join(name_lines or shipper_lines[:1])).strip()
            address = re.sub(r"\s+", " ", ", ".join(address_lines or shipper_lines[1:6])).strip().rstrip("* ")
            return name[:100], name[:100], address[:250] if address else None

    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    if lines and _MBL_RE.fullmatch(lines[0]):
        lines = lines[1:]
    shipper_lines: List[str] = []
    for ln in lines:
        upper = ln.upper()
        if "MARINE & ENGINEERING" in upper or "MARINE&ENGINEERING" in upper:
            break
        if upper in ("ISTANBUL", "ALEXANDRIA", "MERSIN", "AMBARLI"):
            break
        shipper_lines.append(ln)
    if not shipper_lines:
        visual = _visual_section(text)
        m = re.search(
            r"(ONE\s+ULUSLARARASI[^\n]+|^[A-Z][A-Z\s&./'-]{8,80}$)",
            visual,
            re.I | re.M,
        )
        if m:
            name = re.sub(r"\s+IST\d{9,12}$", "", m.group(1).strip(), flags=re.I)
            return name[:100], None, None
        return None, None, None

    name = re.sub(r"\s+IST\d{9,12}$", "", shipper_lines[0], flags=re.I).strip()
    address = re.sub(r"\s+", " ", ", ".join(shipper_lines[1:6]))[:250] if len(shipper_lines) > 1 else None
    lookup = re.sub(r"\s+", " ", name).strip()
    return name[:100], lookup[:100], address


def _extract_mesco_agent(text: str) -> Dict[str, Optional[str]]:
    m = re.search(
        r"(MARINE\s*&\s*ENGINEERING\s+SERVICES\s+COMPANY)\s*\n"
        r"(MESCO\s+[^\n]+(?:\n[^\n]+){0,4})",
        _block_order_section(text),
        re.I,
    )
    if not m:
        m = re.search(
            r"(MARINE\s*&\s*ENGINEERING\s+SERVICES\s+COMPANY)\s*\n"
            r"(MESCO\s+[^\n]+(?:\n[^\n]+){0,4})",
            text,
            re.I,
        )
    if not m:
        return {}
    name = re.sub(r"\s+", " ", m.group(1)).strip()
    addr_blob = re.sub(r"\s+", " ", " ".join(m.group(2).splitlines())).strip()[:250]
    return {
        "delivery_agent": name,
        "delivery_agent_address": addr_blob,
        "mesco_notify2": name,
    }


def _extract_container_summary(text: str) -> Optional[Dict[str, Any]]:
    m = _SUMMARY_RE.search(text or "")
    if not m:
        return None
    type_m = re.search(r"/(\d{2}[A-Z]{2})\b", m.group(0), re.I)
    code = type_m.group(1).upper() if type_m else ""
    return {
        "container": m.group("container").upper(),
        "seal": m.group("seal").upper(),
        "container_type": _CONTAINER_TYPE_BY_CODE.get(code, "40HC" if code.startswith("40") else None),
        "packages": int(m.group("packages")),
        "unit": m.group("unit").upper(),
        "gross": _normalize_weight(m.group("gross")),
        "volume": _normalize_weight(m.group("volume")),
    }


def _extract_consignee(text: str) -> Optional[Dict[str, Optional[str]]]:
    block = _block_order_section(text)
    m = re.search(
        r"^2\.\s*Consignee[^\n]*\n(?P<body>.*?)(?=^(?:3\.|4\.|5\.|6\.|Forwarding\s+Agent|Point\s+and\s+Country|FMC/CHB)|\Z)",
        block,
        re.I | re.S | re.M,
    )
    if not m:
        return None
    lines = [ln.strip() for ln in m.group("body").splitlines() if ln.strip()]
    name_lines: List[str] = []
    rest: List[str] = []
    for ln in lines:
        if not rest and not re.match(r"\d", ln) and not re.search(r"\bTEL\b|\bFAX\b", ln, re.I):
            name_lines.append(ln)
        else:
            rest.append(ln)
    name = re.sub(r"\s+", " ", " ".join(name_lines)).replace("CO.MESCO", "CO. MESCO").strip()
    if not name:
        return None
    contact = next((ln for ln in rest if re.search(r"\bTEL\b|\bFAX\b", ln, re.I)), None)
    address = ", ".join(ln for ln in rest if ln != contact) or None
    return {"name": name[:100], "address": address[:250] if address else None, "contact": contact}


def _extract_notify(text: str) -> Optional[str]:
    block = _block_order_section(text)
    m = re.search(r"3\.\s*Notify\s+Party[^\n]*\n(?P<body>.*?)(?=^\s*4\.|\Z)", block, re.I | re.S | re.M)
    if not m:
        return None
    body = m.group("body")
    if re.search(r"SAME\s+AS\s+CONSIGNEE", body, re.I):
        return "SAME AS CONSIGNEE"
    lines = [
        ln.strip()
        for ln in body.splitlines()
        if ln.strip() and not ln.strip().startswith("(") and not re.match(r"Also\s+Notify", ln.strip(), re.I)
    ]
    name = re.sub(r"\s+", " ", " ".join(lines[:2])).strip()
    return name[:100] or None


def _goods_scope(text: str) -> str:
    m = re.search(
        r"N/M(?P<goods>.*?)(?:\*\*\s*TO\s+BE\s+CONTINUED|Declared\s+Cargo|Freight\s+&\s+Charges|\Z)",
        _visual_section(text),
        re.I | re.S,
    )
    return m.group("goods") if m else ""


def _extract_hs_codes(text: str) -> Optional[str]:
    codes: List[str] = []
    for code in re.findall(r"(?<![\d.])(\d{6,10})(?![\d.])", _goods_scope(text)):
        if code not in codes:
            codes.append(code)
    return ", ".join(codes) if codes else None


def _sea_waybill_date(day: str, month: str, year: str) -> Optional[str]:
    code = _MONTHS.get(month.upper()[:3])
    return f"{int(day):02d}.{code}.{year}" if code else None


def _extract_dates(text: str) -> Dict[str, str]:
    out: Dict[str, Optional[str]] = {}
    m = re.search(r"Date\s+of\s+Issue\s+(\d{1,2})\s+([A-Z]{3})\s+(\d{4})", text, re.I)
    if m:
        out["mesco_dateofissue"] = _sea_waybill_date(*m.groups())
    place = re.search(r"Place\s+of\s+Issue\s+([A-Z][A-Z ,]+?)(?=\s+Signed\b|\s*\n|\Z)", text, re.I)
    if place:
        out["mesco_placeofissue"] = re.sub(r"\s+", " ", place.group(1)).strip()[:80]
    laden = re.search(r"Date\s+Laden\s+on\s+Board\s+(\d{1,2})\s+([A-Z]{3})\s+(\d{4})", text, re.I)
    if laden:
        out["mesco_shippedonboarddate"] = _sea_waybill_date(*laden.groups())
    return {k: v for k, v in out.items() if v}


def _originals_issued(text: str) -> Optional[str]:
    m = re.search(r"issued\s+(\d+)\s+Sea\s+Way\s*bill", text, re.I)
    return m.group(1) if m else None


_CORE_SEA_WAYBILL_FIELDS = (
    "mesco_masterblno",
    "mesco_shipper",
    "mesco_consignee",
    "mesco_vessel",
    "mesco_voytruckno",
    "mesco_origin",
    "mesco_destination",
    "cr401_totalpackages",
    "cr401_totalgrossweight",
)


def sea_waybill_gaps(record: Dict[str, Any]) -> List[str]:
    """Core fields the direct sea waybill parse could not supply. Non-empty means the LLM path should decide."""
    return [key for key in _CORE_SEA_WAYBILL_FIELDS if record.get(key) in (None, "")]


def _is_plausible_vessel(name: Optional[str]) -> bool:
    if not name or len(name.strip()) < 3:
        return False
    return not _BAD_VESSEL_RE.match(name.strip())


def _extract_route_vessel(text: str) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    vessel = voyage = None
    vm = _VESSEL_LINE_RE.search(text)
    if vm:
        vessel = re.sub(r"\s+", " ", vm.group(1)).strip()
        voyage = vm.group(2).strip().upper()

    block = _block_order_section(text)
    cosco_vessel = re.search(
        # A voyage always carries a digit; "HERMES" in "CMA CGM HERMES 0BENXW1MA" is part of the vessel.
        r"Ocean\s+Vessel\s+Voy\.\s*No\.\s*\n\s*([A-Z][A-Z0-9 ]+?)\s+((?=[A-Z0-9]*\d)[A-Z0-9]{6,12})\b",
        block,
        re.I,
    )
    if cosco_vessel:
        vessel = re.sub(r"\s+", " ", cosco_vessel.group(1)).strip()
        voyage = cosco_vessel.group(2).strip().upper()

    cosco_pol = re.search(r"Port\s+of\s+Loading\s*\n\s*([^\n]+)", block, re.I)
    cosco_pod = re.search(r"Port\s+of\s+Discharge\s*\n\s*([^\n]+)", block, re.I)
    if cosco_pol:
        pol = re.sub(r"\s+", " ", cosco_pol.group(1)).strip().replace("/", ", ")
    else:
        pol = None
    if cosco_pod:
        pod = re.sub(r"\s+", " ", cosco_pod.group(1)).strip().replace("/", ", ")
    else:
        pod = None

    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        upper = ln.upper()
        if upper == "ISTANBUL":
            pol = "ISTANBUL"
            if not vessel:
                nxt = lines[i + 1] if i + 1 < len(lines) else ""
                nxt2 = lines[i + 2] if i + 2 < len(lines) else ""
                if nxt and nxt.upper() not in ("ALEXANDRIA", "MERSIN"):
                    inline = _VESSEL_VOYAGE_INLINE_RE.search(nxt)
                    if inline and _is_plausible_vessel(inline.group(1)):
                        vessel = inline.group(1).strip()
                        voyage = inline.group(2).strip()
                    elif _is_plausible_vessel(nxt):
                        vessel = nxt.strip()
                        if nxt2 and re.fullmatch(r"[A-Z0-9]{4,12}", nxt2, re.I):
                            voyage = nxt2.strip()
        if upper == "ALEXANDRIA":
            pod = "ALEXANDRIA"

    if not vessel:
        m = re.search(
            r"(\d{2}/\d{2}/\d{4})\s+([A-Z][A-Z0-9 ]+?)\s+([A-Z]{2,3}\d{2}[A-Z0-9]{2,6})",
            text,
            re.I,
        )
        if m and _is_plausible_vessel(m.group(2)):
            vessel = m.group(2).strip()
            voyage = m.group(3).strip()
    return pol, pod, vessel, voyage


def _attached_list_visual_text(text: str) -> str:
    pages = re.split(r"---\s*PAGE\s*\d+\s*---", text or "", flags=re.I)
    chunks: List[str] = []
    for page in pages[1:]:
        vm = re.search(r"\[VISUAL WORD ORDER\]\s*(.*?)(?:\[BLOCK ORDER\]|\Z)", page, re.I | re.S)
        if vm:
            chunks.append(vm.group(1))
    return "\n".join(chunks)


def _cargo_description_lines(block: str, shipper: Optional[str] = None) -> str:
    lines_out: List[str] = []
    if shipper:
        lines_out.append(f"S/ {shipper}")
    for ln in block.splitlines():
        s = ln.strip()
        if not s or s.upper().startswith("S/"):
            continue
        if re.match(r"^GW\s*:", s, re.I):
            break
        if re.match(r"^TOTAL\s*:", s, re.I):
            break
        if re.match(r"^Signed as Agents", s, re.I):
            break
        lines_out.append(s)
    return "\n".join(lines_out)[:1200]


def extract_arkas_attached_list_cargo(text: str) -> List[Dict[str, Any]]:
    """
    Parse Arkas attached-list cargo rows (S/ shipper blocks + container lines).

    Returns Dynamics-ready cargo line dicts with description, packages, and gross kg.
    """
    visual = _attached_list_visual_text(text)
    if not visual.strip():
        return []

    entries: List[Dict[str, Any]] = []
    seen_shippers: set[str] = set()

    for m in _CONTAINER_CARGO_RE.finditer(visual):
        qty = int(m.group(1))
        unit = m.group(2).upper()
        goods = re.sub(r"\s+", " ", m.group(3)).strip()
        gross = _normalize_weight(m.group(4))
        if gross is None:
            continue
        entries.append(
            {
                "mesco_descriptionofgoods": f"{qty} {unit} {goods}",
                "mesco_noofpackages": qty,
                "mesco_grosskg": gross,
            }
        )

    parts = re.split(r"(?=^S/\s+)", visual, flags=re.M)
    for part in parts:
        part = part.strip()
        if not part.startswith("S/"):
            continue
        sm = re.match(r"S/\s+([^\n]+)\s*\n(.*)", part, re.I | re.S)
        if not sm:
            continue
        shipper = re.sub(r"\s+", " ", sm.group(1)).strip()
        shipper_key = shipper.upper()
        if shipper_key in seen_shippers:
            continue
        body = sm.group(2)
        if re.search(r"^TOTAL\s*:\s*\d+\s+PALLET", body, re.I | re.M):
            continue

        pkg_m = re.search(r"(\d+)\s+(PALLETS?|BOXES?|CARTONS?)", body, re.I)
        packages = int(pkg_m.group(1)) if pkg_m else None
        if packages is not None and packages >= 100:
            continue

        gw_m = re.search(r"GW\s*:\s*([\d,.\s]+)\s*-?\s*KGS?", body, re.I)
        gross = _normalize_weight(gw_m.group(1)) if gw_m else None
        if gross is None:
            gw_m2 = re.search(r"([\d,]+\.[\d]+)\s*-?\s*KGS", body, re.I)
            gross = _normalize_weight(gw_m2.group(1)) if gw_m2 else None

        desc = _cargo_description_lines(body, shipper)
        if not desc and not packages and gross is None:
            continue

        seen_shippers.add(shipper_key)
        row: Dict[str, Any] = {"mesco_descriptionofgoods": desc or f"S/ {shipper}"}
        if packages is not None:
            row["mesco_noofpackages"] = packages
        if gross is not None:
            row["mesco_grosskg"] = gross
        entries.append(row)

    return entries


def _shipper_from_cargo_line(line: Dict[str, Any]) -> Optional[str]:
    desc = (line.get("mesco_descriptionofgoods") or "").strip()
    if not desc:
        return None
    m = re.search(r"^S/\s*([^\n]+)", desc, re.I | re.M)
    if m:
        return m.group(1).strip()[:100]
    first = desc.split("\n", 1)[0].strip()
    return first[:100] if first else None


def _house_slug_from_cargo_line(line: Dict[str, Any], idx: int) -> str:
    shipper = _shipper_from_cargo_line(line)
    if shipper:
        slug = re.sub(r"[^A-Z0-9]+", "", shipper.upper())[:16]
        if slug:
            return slug
    desc = (line.get("mesco_descriptionofgoods") or "").upper()
    if "BOX" in desc:
        return "BOXES"
    return f"CARGO{idx:02d}"


def build_house_records_from_arkas_cargo(
    master_rec: Dict[str, Any],
    cargo_lines: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """One house operation per attached-list shipper line, linked to the master MBL."""
    inherit_keys = (
        "mesco_shipperaddress",
        "mesco_consigneenamecontactno",
        "mesco_consigneeaddress",
        "mesco_notify1",
        "mesco_notifyaddress",
        "mesco_vessel",
        "mesco_voytruckno",
        "mesco_origin",
        "mesco_destination",
        "mesco_transhipmentport",
        "mesco_transporttype",
        "mesco_loadtype",
        "mesco_direction",
        "mesco_pcfreightterm",
        "mesco_acidnumber",
        "mesco_importerstaxno",
        "mesco_foreignsupplierregistrationnumber",
        "mesco_handlinginformation",
        "mesco_freightpayableat",
        "mesco_telexrelease",
        "mesco_shippingline",
        "container_number",
        "seal_number",
        "mesco_containertype",
        "containers",
    )
    master_mbl = (master_rec.get("mesco_masterblno") or "").strip()
    if not master_mbl:
        return []

    records: List[Dict[str, Any]] = []
    seen_hbl: set[str] = set()
    for idx, line in enumerate(cargo_lines, 1):
        if not isinstance(line, dict):
            continue
        slug = _house_slug_from_cargo_line(line, idx)
        hbl = f"{master_mbl}-{slug}"
        suffix = 2
        while hbl.upper() in seen_hbl:
            hbl = f"{master_mbl}-{slug}-{suffix}"
            suffix += 1
        seen_hbl.add(hbl.upper())

        rec = {
            k: master_rec[k]
            for k in inherit_keys
            if master_rec.get(k) not in (None, "", [], {})
        }
        rec["mesco_houseblno"] = hbl
        rec["mesco_masterblno"] = master_mbl
        rec["cargo_lines"] = [line]
        rec["mesco_cargodescription"] = line.get("mesco_descriptionofgoods")
        shipper = _shipper_from_cargo_line(line)
        if shipper:
            rec["mesco_shippernamecontactno"] = shipper
        elif master_rec.get("mesco_shippernamecontactno"):
            rec["mesco_shippernamecontactno"] = master_rec["mesco_shippernamecontactno"]
        if line.get("mesco_noofpackages") is not None:
            rec["cr401_totalpackages"] = line["mesco_noofpackages"]
        if line.get("mesco_grosskg") is not None:
            rec["cr401_totalgrossweight"] = line["mesco_grosskg"]
        rec["_arkas_cargo_house"] = True
        rec["_attached_list_house"] = True
        rec["_per_house_cargo"] = True
        records.append(rec)
    return records


def build_house_records_for_consolidation_sea_waybill(
    master_rec: Dict[str, Any],
    raw_text: str,
) -> List[Dict[str, Any]]:
    """Evergreen attached-list refs, else Arkas per-shipper cargo lines."""
    from app.infrastructure.pdf.parsers.pdf_attached_list import (
        build_house_records_from_attached_list,
        extract_attached_list_house_refs,
    )

    refs = extract_attached_list_house_refs(raw_text)
    if refs:
        return build_house_records_from_attached_list(master_rec, refs)
    cargo_lines = master_rec.get("cargo_lines") or []
    if cargo_lines:
        return build_house_records_from_arkas_cargo(master_rec, cargo_lines)
    return []


def master_record_without_house_cargo(master_rec: Dict[str, Any]) -> Dict[str, Any]:
    """Strip per-line cargo from the master so it is not duplicated on upload."""
    master = dict(master_rec)
    master.pop("cargo_lines", None)
    return master


def _extract_container(text: str) -> Optional[Dict[str, str]]:
    mbl = _extract_master_bl(text) or ""
    for m in _CONTAINER_RE.finditer(text):
        prefix, digits = m.group(1).upper(), m.group(2)
        if prefix in ("PAGE", "TEL", "FAX", "POST", "CODE", "TAX"):
            continue
        candidate = f"{prefix}{digits}"
        if mbl and candidate in mbl:
            continue
        if len(digits) >= 6:
            return {
                "container_number": candidate,
                "container_type": "40HC",
            }
    return None


def _normalize_weight(value: str) -> Optional[float]:
    cleaned = re.sub(r"[^\d.,]", "", value or "")
    if not cleaned:
        return None
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", cleaned):
        cleaned = cleaned.replace(",", "")
    elif "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _build_cargo_description(
    text: str,
    packages: Optional[int],
    gross: Optional[float],
    unit: Optional[str] = None,
) -> str:
    parts: List[str] = []
    if re.search(r"AS\s+PER\s+ATTACHED\s+LIST|TO\s+BE\s+CONTINUED\s+ON\s+ATTACHED\s+LIST", text, re.I):
        parts.append("AS PER ATTACHED LIST")
    route_m = _CONSOLIDATION_ROUTE_RE.search(text)
    if route_m:
        parts.append(re.sub(r"\s+", " ", route_m.group(0)).strip()[:400])
    elif re.search(r"CONSOLIDAT(?:ION|ED)\s+CARGO", text, re.I):
        parts.append("CONSOLIDATED CARGO")
    if packages:
        parts.append(f"{packages} {unit or 'PALLETS'}")
    if gross:
        parts.append(f"GW: {gross:,.3f} KGS".replace(",", ""))
    return "\n".join(parts) if parts else "CONSOLIDATION CARGO — AS PER ATTACHED LIST"


def parse_consolidation_sea_waybill(text: str) -> Optional[Dict[str, Any]]:
    if not is_consolidation_sea_waybill(text):
        return None

    mbl = _extract_master_bl(text)
    shipper_name, shipper_lookup, shipper_addr = _extract_shipper(text)
    pol, pod, vessel, voyage = _extract_route_vessel(text)
    summary = _extract_container_summary(text)
    container = _extract_container(text)
    agent = _extract_mesco_agent(text)
    if summary:
        container = {
            "container_number": summary["container"],
            "seal_number": summary["seal"],
            "container_type": summary["container_type"],
        }

    total_m = _TOTAL_RE.search(text)
    packages = int(total_m.group(1)) if total_m else None
    gross = _normalize_weight(total_m.group(2)) if total_m else None
    volume: Optional[float] = None
    unit: Optional[str] = None
    cosco_total = _COSCO_TOTAL_RE.search(text)
    if summary:
        # The container summary line carries the true totals; the first goods line does not
        # (its weight can run into an HS code: "853650 36.000KGS" read as 85365036 kg).
        packages = summary["packages"]
        unit = summary["unit"]
        gross = summary["gross"]
        volume = summary["volume"]
        goods = re.sub(r"\s+", " ", _goods_scope(text)).strip()
        goods = re.sub(r"ACID\s*:?\s*\d+|FOREIGN\s+EXPORTER", " ", goods)
        goods = re.sub(r"\s+", " ", goods).strip()
    elif cosco_total:
        packages = int(cosco_total.group(1))
        goods = re.sub(r"\s+", " ", cosco_total.group(2)).strip()
        gross = _normalize_weight(cosco_total.group(3))
        volume = _normalize_weight(cosco_total.group(4))
    else:
        goods = ""

    record: Dict[str, Any] = {
        "document_type": "consolidation_sea_waybill",
        "extraction_method": "pdf_sea_waybill_direct",
        "mesco_transporttype": 300000000,
        "mesco_loadtype": 300000000,
        "mesco_direction": 300000000,
        "mesco_consolidation": True,
        "mesco_blstatus": 886150001,
        "mesco_pcfreightterm": "PREPAID",
    }

    if mbl:
        record["mesco_masterblno"] = mbl
    if shipper_name:
        record["mesco_shippernamecontactno"] = shipper_name
    if shipper_lookup:
        record["mesco_shipper"] = shipper_lookup
    if shipper_addr:
        record["mesco_shipperaddress"] = shipper_addr
    if pol:
        record["mesco_origin"] = pol
    if pod:
        record["mesco_destination"] = pod
    if vessel:
        record["mesco_vessel"] = vessel[:50]
    if voyage:
        record["mesco_voytruckno"] = voyage[:30]
    if packages is not None:
        record["cr401_totalpackages"] = packages
    if gross is not None:
        record["cr401_totalgrossweight"] = gross
    if volume is not None:
        record["cr401_totalvolume"] = volume
    if container:
        record["container_number"] = container["container_number"]
        record["containers"] = [container]
        record["mesco_containertype"] = container.get("container_type")
        record["cr401_totalteus"] = 1

    acid_m = _ACID_RE.search(text)
    if acid_m:
        record["mesco_acidnumber"] = acid_m.group(1)
    imp_m = _IMPORTER_TAX_RE.search(text)
    if imp_m:
        record["mesco_importerstaxno"] = imp_m.group(1)
    exp_m = _EXPORTER_RE.search(text)
    if exp_m:
        record["mesco_foreignsupplierregistrationnumber"] = exp_m.group(1)

    if re.search(r"ARKAS", text, re.I):
        record["mesco_shippingline"] = "ARKAS DENIZCILIK VE NAKLIYAT A.S."
    elif re.search(r"COSCO\s+SHIPPING", text, re.I):
        record["mesco_shippingline"] = "COSCO SHIPPING LINES CO.,LTD."

    record.update({k: v for k, v in agent.items() if v})

    consignee = _extract_consignee(text)
    if not consignee and agent.get("delivery_agent"):
        consignee = {
            "name": agent["delivery_agent"],
            "address": agent.get("delivery_agent_address"),
            "contact": None,
        }
    if consignee:
        record["mesco_consignee"] = consignee["name"]
        record["mesco_consigneenamecontactno"] = consignee["name"]
        if consignee.get("address"):
            record["mesco_consigneeaddress"] = consignee["address"]
        if consignee.get("contact"):
            record["mesco_consigneecontactnumber"] = consignee["contact"]
    notify = _extract_notify(text)
    if notify:
        record["mesco_notify1"] = notify
    hs_codes = _extract_hs_codes(text)
    if hs_codes:
        record["mesco_hscode"] = hs_codes
    record.update(_extract_dates(text))
    originals = _originals_issued(text)
    if originals:
        record["mesco_nooforgbls"] = originals
    if re.search(r"TELEX\s+RELEASE|EXPRESS\s+RELEASE", text, re.I) or re.search(r"ARKAS", text, re.I):
        record["mesco_telexrelease"] = True

    cargo_lines = extract_arkas_attached_list_cargo(text)
    if cargo_lines:
        record["cargo_lines"] = cargo_lines
        record["mesco_cargodescription"] = _build_cargo_description(text, packages, gross, unit)
    else:
        record["mesco_cargodescription"] = _build_cargo_description(text, packages, gross, unit)

    if mbl:
        record["mesco_bookingnumber"] = mbl
    booking_m = re.search(r"Booking\s+No\.\s*\n\s*([A-Z0-9-]{5,30})", _block_order_section(text), re.I)
    if booking_m:
        record["mesco_bookingnumber"] = booking_m.group(1).strip()
    if goods:
        record["mesco_cargodescription"] = "\n".join(
            part for part in (goods, record.get("mesco_cargodescription")) if part
        )[:1200]

    if not record.get("mesco_masterblno"):
        return None
    return record
