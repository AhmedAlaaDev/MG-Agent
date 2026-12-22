"""
AMASS-style consolidation PDFs: one house B/L per page (a second sheet may continue it), all on one container.

This module only finds which pages belong to which B/L. Reading the fields is done per B/L by the LLM
(app.application.amass_multi_bl), so a long file is a handful of short, parallel calls instead of one very long one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

from app.infrastructure.pdf.parsers.pdf_multi_bl import split_pdf_pages

# The carrier agent's own wording; the layout is recognised from this, never shown to the user.
_SIGNATURE_RE = re.compile(r"AMASS\s+FREIGHT|License\s+No\.\s*SMTC", re.I)
# A house B/L number: 4-5 letters then 8-12 digits and an optional letter. A container (4 letters + 7 digits) is shorter.
_BL_TOKEN_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{4,5}\d{8,12}[A-Z]?)(?![A-Z0-9])")
_PREFERRED_BL_RE = re.compile(r"^AMIGL\d{9}[A-Z]$")


@dataclass(frozen=True)
class AmassGroup:
    """The pages of one B/L, in order."""

    bl_number: str
    pages: List[int]


def _page_bl_number(page_text: str) -> Optional[str]:
    tokens = _BL_TOKEN_RE.findall(page_text or "")
    for token in tokens:
        if _PREFERRED_BL_RE.match(token):
            return token
    return tokens[0] if tokens else None


def detect_amass_multi_bl(raw_text: str) -> Optional[List[AmassGroup]]:
    """The B/L groups when the text is an AMASS-style multi-B/L PDF with two or more distinct B/Ls, else None."""
    pages = split_pdf_pages(raw_text)
    if len(pages) < 2 or not any(_SIGNATURE_RE.search(text) for _no, text in pages):
        return None

    groups: List[AmassGroup] = []
    for page_no, text in pages:
        bl = _page_bl_number(text)
        known = next((group for group in groups if group.bl_number == bl), None) if bl else None
        if known:
            known.pages.append(page_no)  # another sheet of a B/L already seen
        elif bl:
            groups.append(AmassGroup(bl_number=bl, pages=[page_no]))
        elif groups:
            groups[-1].pages.append(page_no)  # no number on this sheet: it continues the previous B/L
        # a leading page with no B/L number carries nothing to extract

    distinct = {group.bl_number for group in groups}
    return groups if len(distinct) >= 2 else None
