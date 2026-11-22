"""Per-stage timing of the FAR137 pipeline, measured in process with a monotonic high-resolution clock.

Stages: PDF open and native word extraction (PyMuPDF), template detection and charge-table parsing (parser),
financial validation and candidate generation (RCL Sales), response JSON serialization.
Run from the FastAPI project root:  python scripts/benchmarks/stage_timing.py <pdf_folder> <repeats>
"""

import json
import os
import statistics
import sys
import time

import fitz

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from app.application.rcl_sales import build_rcl_sales_extraction  # noqa: E402
from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import (  # noqa: E402
    _page_words,
    parse_rcl_import_invoice_words,
)


def _ms(start_ns: int) -> float:
    return (time.perf_counter_ns() - start_ns) / 1e6


def one_run(pdf: bytes) -> dict:
    t = {}
    s = time.perf_counter_ns()
    document = fitz.open(stream=pdf, filetype="pdf")
    try:
        words = _page_words(document[0])
        page_count = document.page_count
    finally:
        document.close()
    t["pdf_open_and_words"] = _ms(s)

    s = time.perf_counter_ns()
    payload = parse_rcl_import_invoice_words(words, page_count=page_count)
    t["template_and_charge_parse"] = _ms(s)

    s = time.perf_counter_ns()
    result = build_rcl_sales_extraction(payload, file_sha256="0" * 64)
    t["validation_and_candidates"] = _ms(s)

    s = time.perf_counter_ns()
    body = json.dumps({"success": True, "data": result})
    t["response_serialization"] = _ms(s)
    t["bytes_out"] = len(body)
    return t


def main() -> None:
    folder, repeats = sys.argv[1], int(sys.argv[2])
    files = sorted(f for f in os.listdir(folder) if f.endswith(".pdf"))
    for name in files:
        pdf = open(os.path.join(folder, name), "rb").read()
        one_run(pdf)  # warm-up
        runs = [one_run(pdf) for _ in range(repeats)]
        row = {"file": name, "pdf_bytes": len(pdf), "repeats": repeats}
        for key in ("pdf_open_and_words", "template_and_charge_parse", "validation_and_candidates", "response_serialization"):
            values = [r[key] for r in runs]
            row[key + "_p50_ms"] = round(statistics.median(values), 3)
            row[key + "_max_ms"] = round(max(values), 3)
        row["total_p50_ms"] = round(statistics.median(
            sum(r[k] for k in ("pdf_open_and_words", "template_and_charge_parse", "validation_and_candidates", "response_serialization")) for r in runs), 3)
        print(json.dumps(row))


if __name__ == "__main__":
    main()
