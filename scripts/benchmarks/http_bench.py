"""HTTP load driver for POST /api/rcl-sales/extract against a running server.

It sends real multipart requests over TCP, so the numbers include upload, parsing and response time.
Server memory is sampled from the server process (Windows working set) through the Win32 API. No data
from the PDFs is logged; only timings, status codes and counts are written.

Example (from the FastAPI project root):
  python scripts/benchmarks/http_bench.py --base http://127.0.0.1:8099 --folder tests/test_fixtures/rcl/real \
      --mode single --concurrency 1 --repeats 5 --server-pid 1234
"""

import argparse
import asyncio
import ctypes
import json
import os
import statistics
import time
from ctypes import wintypes

import httpx

ENDPOINT = "/api/rcl-sales/extract"


class _ProcessMemory(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def working_set_mb(pid: int) -> tuple[float, float]:
    """Current and peak working set of a process, in MB. Returns (0, 0) when the process cannot be read."""
    handle = ctypes.windll.kernel32.OpenProcess(0x0410, False, pid)  # QUERY_INFORMATION | VM_READ
    if not handle:
        return 0.0, 0.0
    try:
        counters = _ProcessMemory()
        counters.cb = ctypes.sizeof(_ProcessMemory)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return 0.0, 0.0
        return counters.WorkingSetSize / 1048576, counters.PeakWorkingSetSize / 1048576
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def pdf_files(folder: str) -> list[tuple[str, bytes]]:
    names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".pdf"))
    files = []
    for name in names:
        with open(os.path.join(folder, name), "rb") as handle:
            files.append((name, handle.read()))
    return files


def build_jobs(files, mode: str, files_per_request: int, requests_total: int):
    """Each job is one HTTP request, a list of (filename, bytes). Files cycle through the folder."""
    jobs = []
    index = 0
    per_request = 1 if mode == "single" else files_per_request
    for _ in range(requests_total):
        batch = []
        for _ in range(per_request):
            batch.append(files[index % len(files)])
            index += 1
        jobs.append(batch)
    return jobs


async def run_once(client: httpx.AsyncClient, base: str, job, auth: str | None) -> dict:
    headers = {"Authorization": auth} if auth else {}
    parts = [("file", (name, data, "application/pdf")) for name, data in job]
    started = time.perf_counter_ns()
    retry_after = None
    try:
        response = await client.post(base + ENDPOINT, files=parts, headers=headers, timeout=600)
        status = response.status_code
        retry_after = response.headers.get("retry-after")
    except httpx.HTTPError as exc:
        status = type(exc).__name__
    elapsed_ms = (time.perf_counter_ns() - started) / 1e6
    return {"files": len(job), "status": status, "latency_ms": elapsed_ms, "retry_after": retry_after}


async def drive(base: str, jobs, concurrency: int, auth_for) -> dict:
    semaphore = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=concurrency + 4)) as client:

        async def guarded(index: int, job):
            async with semaphore:
                return await run_once(client, base, job, auth_for(index))

        started = time.perf_counter_ns()
        results = await asyncio.gather(*(guarded(i, job) for i, job in enumerate(jobs)))
        wall_ms = (time.perf_counter_ns() - started) / 1e6
    return {"wall_ms": wall_ms, "results": results}


def summarise(outcome: dict, pid: int | None) -> dict:
    results = outcome["results"]
    latencies = sorted(r["latency_ms"] for r in results)

    def pct(p: float) -> float:
        return latencies[min(len(latencies) - 1, int(round(p * (len(latencies) - 1))))]

    files_total = sum(r["files"] for r in results)
    wall_s = outcome["wall_ms"] / 1000
    current_mb, peak_mb = working_set_mb(pid) if pid else (0.0, 0.0)
    statuses: dict[str, int] = {}
    for r in results:
        statuses[str(r["status"])] = statuses.get(str(r["status"]), 0) + 1
    return {
        "requests": len(results),
        "files_sent": files_total,
        "wall_s": round(wall_s, 3),
        "requests_per_s": round(len(results) / wall_s, 2),
        "files_per_s": round(files_total / wall_s, 2),
        "p50_request_ms": round(pct(0.50), 1),
        "p95_request_ms": round(pct(0.95), 1),
        "p99_request_ms": round(pct(0.99), 1),
        "statuses": statuses,
        "server_working_set_mb_now": round(current_mb, 1),
        "server_peak_working_set_mb": round(peak_mb, 1),
        "retry_after_seen": any(r["retry_after"] for r in results),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--folder", required=True)
    parser.add_argument("--mode", choices=["single", "batch"], default="single")
    parser.add_argument("--files-per-request", type=int, default=1)
    parser.add_argument("--requests", type=int, default=0, help="requests per run (default: concurrency)")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--server-pid", type=int, default=0)
    parser.add_argument("--users", type=int, default=0, help="number of distinct Ticket identities to rotate")
    args = parser.parse_args()

    files = pdf_files(args.folder)
    total_requests = args.requests or max(1, args.concurrency)
    jobs = build_jobs(files, args.mode, args.files_per_request, total_requests)

    def auth_for(index: int):
        return f"Ticket bench-user-{index % args.users}" if args.users else None

    for _ in range(args.warmup):
        asyncio.run(drive(args.base, jobs, args.concurrency, auth_for))
    runs = []
    for _ in range(args.repeats):
        outcome = asyncio.run(drive(args.base, jobs, args.concurrency, auth_for))
        runs.append(summarise(outcome, args.server_pid or None))
    row = {
        "mode": args.mode,
        "files_per_request": 1 if args.mode == "single" else args.files_per_request,
        "concurrency": args.concurrency,
        "requests_per_run": total_requests,
        "repeats": args.repeats,
        "users": args.users,
        "median_wall_s": round(statistics.median(r["wall_s"] for r in runs), 3),
        "median_files_per_s": round(statistics.median(r["files_per_s"] for r in runs), 2),
        "median_p50_request_ms": round(statistics.median(r["p50_request_ms"] for r in runs), 1),
        "median_p95_request_ms": round(statistics.median(r["p95_request_ms"] for r in runs), 1),
        "median_p99_request_ms": round(statistics.median(r["p99_request_ms"] for r in runs), 1),
        "statuses_last_run": runs[-1]["statuses"],
        "server_peak_working_set_mb": max(r["server_peak_working_set_mb"] for r in runs),
        "retry_after_seen": any(r["retry_after_seen"] for r in runs),
    }
    print(json.dumps(row))


if __name__ == "__main__":
    main()
