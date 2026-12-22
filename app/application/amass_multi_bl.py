"""
Fast extraction of AMASS-style multi-B/L PDFs: one LLM call per B/L, run in parallel.

The whole file used to go to the model as one request that wrote every B/L in turn (minutes). Each B/L is short, so
the calls are independent and finish together. Results keep the file's order. A call that fails leaves that B/L with
its number and the original text only, and the failure is reported; it never drops the other B/Ls.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from app.infrastructure.ai.ai_extractor import _merge_llm_usage, extract_records_with_azure_openai
from app.infrastructure.pdf.parsers.pdf_amass_multi_bl import AmassGroup
from app.infrastructure.pdf.parsers.pdf_multi_bl import split_pdf_pages

logger = logging.getLogger(__name__)

MAX_PARALLEL_CALLS = 6


def _group_text(group: AmassGroup, page_texts: Dict[int, str]) -> str:
    return "\n".join(f"--- PAGE {no} ---\n{page_texts.get(no, '')}" for no in group.pages)


def _read_group(group: AmassGroup, scoped_text: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], Optional[str]]:
    """(record, llm usage, error) for one B/L."""
    try:
        payload = extract_records_with_azure_openai(scoped_text, page_scope=True)
    except Exception as exc:  # one B/L failing must not lose the rest
        logger.warning("AMASS B/L %s could not be read: %s", group.bl_number, exc)
        return {}, None, f"{group.bl_number}: {exc}"
    records = payload.get("records") or []
    return (dict(records[0]) if records else {}), payload.get("_llm_usage"), None


def _own_bl_number(record: Dict[str, Any], group: AmassGroup, scoped_text: str) -> str:
    """The model's number when it is printed in this B/L's pages, otherwise the number the pages were grouped by."""
    given = str(record.get("mesco_masterblno") or "").strip()
    if given and re.sub(r"\s+", "", given).upper() in re.sub(r"\s+", "", scoped_text).upper():
        return given
    return group.bl_number


_NUMBER_WORDS = {
    "ZERO": "0", "ONE": "1", "TWO": "2", "THREE": "3", "FOUR": "4", "FIVE": "5",
    "SIX": "6", "SEVEN": "7", "EIGHT": "8", "NINE": "9", "TEN": "10",
}


def _original_count_as_digits(value: Any) -> Any:
    """`THREE` / `ZERO (0)` -> `3` / `0`, the form the rest of the pipeline stores. Anything else is left as read."""
    text = str(value or "").strip().upper()
    word = re.match(r"^([A-Z]+)\b", text)
    if word and word.group(1) in _NUMBER_WORDS:
        return _NUMBER_WORDS[word.group(1)]
    return value


def extract_amass_multi_bl_records(
    groups: List[AmassGroup],
    raw_text: str,
    quality: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """One record per B/L group, in file order, plus warnings for any B/L that could not be read."""
    page_texts = dict(split_pdf_pages(raw_text))
    scoped = [_group_text(group, page_texts) for group in groups]

    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_CALLS, len(groups))) as pool:
        results = list(pool.map(_read_group, groups, scoped))

    records: List[Dict[str, Any]] = []
    warnings: List[str] = []
    usages: List[Dict[str, Any]] = []
    for group, text, (record, usage, error) in zip(groups, scoped, results):
        if usage:
            usages.append(usage)
        if error:
            warnings.append(f"amass_bl_unread: {error}")
        record["mesco_masterblno"] = _own_bl_number(record, group, text)
        if record.get("mesco_nooforgbls") is not None:
            record["mesco_nooforgbls"] = _original_count_as_digits(record["mesco_nooforgbls"])
        record["source_page"] = group.pages[0]
        record["_page_number"] = group.pages[0]
        record["_page_text"] = text
        records.append(record)

    merged = _merge_llm_usage(usages)
    if merged:
        quality["llm_usage"] = merged
        quality["llm_usage_available"] = True
    quality["per_page_llm_calls"] = len(groups)
    quality["amass_bl_count"] = len(groups)
    quality["amass_unread_bl_count"] = len(warnings)
    return records, warnings
