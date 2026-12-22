"""In-process comparison of sequential, thread-pool and process-pool FAR137 extraction.

Measures the extraction work itself (open, word extraction, parse, validation, candidates) for N PDFs,
with a warm-up and repeated runs, using a monotonic high-resolution clock.
Run from the FastAPI project root:  python scripts/benchmarks/parallel_modes.py <pdf_folder> <copies> <repeats>
"""

import json
import os
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)


def extract_one(pdf: bytes) -> int:
    """Full extraction for one PDF. Returns the number of Sales Line Candidates, so results can be checked."""
    import hashlib

    from app.application.rcl_sales import build_rcl_sales_extraction
    from app.infrastructure.pdf.parsers.pdf_rcl_import_invoice import parse_rcl_import_invoice_pdf

    payload = parse_rcl_import_invoice_pdf(pdf)
    result = build_rcl_sales_extraction(payload, file_sha256=hashlib.sha256(pdf).hexdigest())
    return len(result["salesLineCandidates"])


def run_sequential(pdfs):
    return [extract_one(p) for p in pdfs]


def run_threads(pdfs, workers):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(extract_one, pdfs))


def run_processes(pool, pdfs):
    return list(pool.map(extract_one, pdfs, chunksize=1))


def timed(fn, repeats):
    fn()  # warm-up
    samples = []
    for _ in range(repeats):
        started = time.perf_counter_ns()
        fn()
        samples.append((time.perf_counter_ns() - started) / 1e9)
    return samples


def main() -> None:
    folder, copies, repeats = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    names = sorted(n for n in os.listdir(folder) if n.endswith(".pdf"))
    base = [open(os.path.join(folder, n), "rb").read() for n in names]
    pdfs = base * copies  # duplicated performance fixtures, not unique business invoices
    count = len(pdfs)
    expected_candidates = sum(run_sequential(base))

    def report(label, samples, outputs_ok=True):
        median = statistics.median(samples)
        print(json.dumps({
            "mode": label,
            "pdfs": count,
            "repeats": repeats,
            "median_total_s": round(median, 3),
            "min_total_s": round(min(samples), 3),
            "max_total_s": round(max(samples), 3),
            "pdfs_per_s": round(count / median, 2),
            "candidates_ok": outputs_ok,
        }), flush=True)

    seq = timed(lambda: run_sequential(pdfs), repeats)
    got = run_sequential(pdfs)
    report("sequential", seq, sum(got) == expected_candidates * copies)

    for workers in (2, 4, 8):
        samples = timed(lambda w=workers: run_threads(pdfs, w), repeats)
        got = run_threads(pdfs, workers)
        report(f"threads_{workers}", samples, sum(got) == expected_candidates * copies)

    for workers in (2, 4):
        with ProcessPoolExecutor(max_workers=workers) as pool:
            samples = timed(lambda p=pool: run_processes(p, pdfs), repeats)
            got = run_processes(pool, pdfs)
        report(f"processes_{workers}", samples, sum(got) == expected_candidates * copies)


if __name__ == "__main__":
    main()
