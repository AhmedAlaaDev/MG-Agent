"""Sustained, multi-caller load on POST /api/rcl-sales/extract, with memory sampled over the run.

Each simulated client sends batches back to back for the whole duration. Clients are spread over `--users`
distinct Authorization tokens, so the per-caller limit is exercised as it is in production. Every outcome is
counted (200, 429, 503, other statuses and transport errors). Memory is the working set of the server process
and its direct children (the parse workers), sampled every `--sample-seconds`.

Only timings, status codes and counts are printed. No PDF content is logged.

Example (from the FastAPI project root, against a running server):
  python scripts/benchmarks/sustained_bench.py --base http://127.0.0.1:8099 --folder tests/test_fixtures/rcl/real \
      --server-pid 1234 --duration 120 --concurrency 4 --users 4 --files-per-request 8
"""

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import time

import httpx

DEFAULT_ENDPOINT = "/api/rcl-sales/extract"

# Set from --jwt-tenant. Each simulated caller then sends an unsigned JWT-shaped token that the application checks
# (organisation audience, tenant, expiry) before Dynamics is asked. Signatures are not checked here.
JWT_TENANT = ""
JWT_ORG = ""


_TOKENS: dict[int, str] = {}


def jwt_for(number: int) -> str:
    """One token per simulated caller, reused for every request, as a real client does."""
    import base64
    import json as _json

    if number in _TOKENS:
        return _TOKENS[number]

    def part(data):
        return base64.urlsafe_b64encode(_json.dumps(data).encode()).decode().rstrip("=")

    oid = f"{number:08x}-0000-4000-8000-{number:012x}"
    payload = {"aud": JWT_ORG, "tid": JWT_TENANT, "idtyp": "user", "oid": oid, "exp": time.time() + 3600}
    _TOKENS[number] = f"{part({'alg': 'none'})}.{part(payload)}.sig"
    return _TOKENS[number]
ACTIVE_ENDPOINT = DEFAULT_ENDPOINT


def pdf_files(folder: str) -> list[tuple[str, bytes]]:
    names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".pdf"))
    files = []
    for name in names:
        with open(os.path.join(folder, name), "rb") as handle:
            files.append((name, handle.read()))
    return files


def tree_working_set_mb(pid: int) -> float:
    """Working set of a process and its direct children, in MB. Read through PowerShell (Windows)."""
    script = (
        f"$p = {int(pid)}; "
        "$ids = @($p) + @(Get-CimInstance Win32_Process -Filter \"ParentProcessId=$p\" | ForEach-Object ProcessId); "
        "($ids | ForEach-Object { (Get-Process -Id $_ -ErrorAction SilentlyContinue).WorkingSet64 } | Measure-Object -Sum).Sum"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60
    )
    value = result.stdout.strip()
    return round(int(value) / 1048576, 1) if value.isdigit() else 0.0


async def sample_memory(pid: int, every: float, samples: list[float], stop: asyncio.Event) -> None:
    while not stop.is_set():
        samples.append(await asyncio.to_thread(tree_working_set_mb, pid))
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except asyncio.TimeoutError:
            pass


async def client_loop(
    index: int,
    client: httpx.AsyncClient,
    base: str,
    files: list[tuple[str, bytes]],
    per_request: int,
    users: int,
    deadline: float,
    outcomes: list[dict],
) -> None:
    sequence = 0
    while time.monotonic() < deadline:
        batch = [files[(sequence + offset) % len(files)] for offset in range(per_request)]
        sequence += per_request
        parts = [("file", (name, data, "application/pdf")) for name, data in batch]
        headers = {"Authorization": "Bearer " + (jwt_for(index % users) if JWT_TENANT else f"user-{index % users}-token")} if users else {}
        started = time.perf_counter_ns()
        try:
            response = await client.post(base + ACTIVE_ENDPOINT, files=parts, headers=headers, timeout=600)
            status = response.status_code
            retry_after = response.headers.get("retry-after")
            accepted = status == 200  # admitted and processed, even if some files inside failed
            code = None
            if status != 200:
                try:
                    body = response.json()
                    code = (body.get("error") or body.get("detail") or {}).get("code")
                except ValueError:
                    code = None
        except httpx.HTTPError as exc:
            status, retry_after, accepted, code = type(exc).__name__, None, False, None
        outcomes.append(
            {
                "status": status,
                "code": code,
                "latency_ms": (time.perf_counter_ns() - started) / 1e6,
                "files": len(batch),
                "retry_after": retry_after,
                "accepted": accepted,
            }
        )


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))]


async def run(args) -> dict:
    files = pdf_files(args.folder)
    outcomes: list[dict] = []
    samples: list[float] = []
    stop = asyncio.Event()
    limits = httpx.Limits(max_connections=args.concurrency + 4, max_keepalive_connections=args.concurrency + 4)
    async with httpx.AsyncClient(limits=limits) as client:
        sampler = asyncio.create_task(sample_memory(args.server_pid, args.sample_seconds, samples, stop))
        started = time.monotonic()
        deadline = started + args.duration
        await asyncio.gather(
            *(
                client_loop(i, client, args.base, files, args.files_per_request, args.users, deadline, outcomes)
                for i in range(args.concurrency)
            )
        )
        elapsed = time.monotonic() - started
        stop.set()
        await sampler

    accepted = [o for o in outcomes if o["accepted"]]
    latencies = [o["latency_ms"] for o in accepted]
    statuses: dict[str, int] = {}
    for outcome in outcomes:
        key = str(outcome["status"]) + (f":{outcome['code']}" if outcome.get("code") else "")
        statuses[key] = statuses.get(key, 0) + 1
    retry_expected = [o for o in outcomes if o["status"] in (429, 503)]
    working = [s for s in samples if s > 0]
    return {
        "concurrency": args.concurrency,
        "users": args.users,
        "files_per_request": args.files_per_request,
        "duration_s": round(elapsed, 1),
        "requests": len(outcomes),
        "statuses": statuses,
        "accepted_requests": len(accepted),
        "accepted_files_per_s": round(sum(o["files"] for o in accepted) / elapsed, 2),
        "accepted_p50_ms": round(percentile(latencies, 0.50), 1),
        "accepted_p95_ms": round(percentile(latencies, 0.95), 1),
        "accepted_p99_ms": round(percentile(latencies, 0.99), 1),
        "refusals_with_retry_after": sum(1 for o in retry_expected if o["retry_after"]),
        "refusals": len(retry_expected),
        "transport_errors": sum(1 for o in outcomes if isinstance(o["status"], str)),
        "server_tree_mb_first": working[0] if working else 0.0,
        "server_tree_mb_median": round(statistics.median(working), 1) if working else 0.0,
        "server_tree_mb_max": max(working) if working else 0.0,
        "server_tree_mb_last": working[-1] if working else 0.0,
        "memory_samples": len(working),
    }


def main() -> None:
    global ACTIVE_ENDPOINT
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--folder", required=True)
    parser.add_argument("--server-pid", type=int, required=True)
    parser.add_argument("--duration", type=float, default=60)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--users", type=int, default=0, help="distinct tokens to rotate; 0 = no Authorization")
    parser.add_argument("--files-per-request", type=int, default=1)
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="extract route to load")
    parser.add_argument("--jwt-tenant", default="", help="send JWT-shaped tokens for this tenant")
    parser.add_argument("--jwt-org", default="", help="audience of those tokens (the Dynamics organisation URL)")
    parser.add_argument("--sample-seconds", type=float, default=3.0)
    args = parser.parse_args()
    global JWT_TENANT, JWT_ORG
    ACTIVE_ENDPOINT = args.endpoint
    JWT_TENANT, JWT_ORG = args.jwt_tenant, (args.jwt_org.rstrip("/") + "/" if args.jwt_org else "")
    print(json.dumps(asyncio.run(run(args))), flush=True)


if __name__ == "__main__":
    main()
