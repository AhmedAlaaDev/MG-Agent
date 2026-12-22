"""Result integrity and small-upload fairness against a running server.

1. Reference: each fixture PDF is extracted alone once. These single-file results are the expected values.
2. Integrity: concurrent callers send batches of mixed fixtures in rotating order. Every result must be
   present once, in the sent order, successful, and equal to its reference. Missing, duplicated, reordered
   or differing results are counted.
3. Fairness: a single-file probe (its own caller) is timed alone, then while large batches run.

Only counts and timings are printed. No PDF content is logged.

Example:
  python scripts/benchmarks/integrity_fairness.py --base http://127.0.0.1:8099 --folder tests/test_fixtures/rcl/real \
      --rounds 40 --clients 8 --probe-seconds 60
"""

import argparse
import asyncio
import json
import os
import time
import zlib

import httpx

ENDPOINT = "/api/rcl-sales/extract"


def pdf_files(folder: str) -> list[tuple[str, bytes]]:
    names = sorted(n for n in os.listdir(folder) if n.lower().endswith(".pdf"))
    return [(n, open(os.path.join(folder, n), "rb").read()) for n in names]


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))], 1) if ordered else 0.0


async def post(client, base, parts, user):
    headers = {"Authorization": f"Bearer user-{zlib.crc32(user.encode()) % 100000}-token"}
    return await client.post(base + ENDPOINT, files=parts, headers=headers, timeout=600)


async def reference(client, base, files):
    expected = {}
    for name, data in files:
        response = await post(client, base, [("file", (name, data, "application/pdf"))], "reference")
        body = response.json()
        assert response.status_code == 200 and body["success"], (name, response.text[:200])
        expected[name] = body["data"]
    return expected


async def integrity(client, base, files, expected, rounds, clients):
    counts = {"batches": 0, "results": 0, "missing": 0, "duplicated": 0, "reordered": 0,
              "failed_status": 0, "mismatched": 0, "transport_errors": 0, "refused": 0}
    lock = asyncio.Lock()

    async def client_loop(index):
        for round_no in range(rounds):
            offset = (index * 3 + round_no) % len(files)
            batch = [files[(offset + k) % len(files)] for k in range(8)]
            parts = [("file", (n, d, "application/pdf")) for n, d in batch]
            try:
                response = await post(client, base, parts, f"integrity-{index}")
            except httpx.HTTPError:
                async with lock:
                    counts["transport_errors"] += 1
                continue
            async with lock:
                if response.status_code in (429, 503):
                    counts["refused"] += 1
                    continue
                if response.status_code != 200:
                    counts["failed_status"] += 1
                    continue
                body = response.json()
                results = body["results"]
                counts["batches"] += 1
                counts["results"] += len(results)
                names = [r["filename"] for r in results]
                indexes = [r["index"] for r in results]
                if sorted(indexes) != list(range(len(batch))):
                    counts["missing"] += abs(len(batch) - len(set(indexes)))
                if len(set(names)) != len(names):
                    counts["duplicated"] += 1
                if names != [n for n, _ in batch]:
                    counts["reordered"] += 1
                for result, (name, _) in zip(results, batch):
                    if not result["success"] or result["data"] != expected[name]:
                        counts["mismatched"] += 1

    await asyncio.gather(*(client_loop(i) for i in range(clients)))
    return counts


async def probe(client, base, files, seconds, user="probe"):
    latencies = []
    refused = 0
    deadline = time.monotonic() + seconds
    name, data = files[0]
    while time.monotonic() < deadline:
        started = time.perf_counter()
        response = await post(client, base, [("file", (name, data, "application/pdf"))], user)
        if response.status_code == 200:
            latencies.append((time.perf_counter() - started) * 1000)
        else:
            refused += 1
        await asyncio.sleep(0.25)
    return {"probes": len(latencies), "refused": refused, "p50_ms": percentile(latencies, 0.5),
            "p95_ms": percentile(latencies, 0.95), "max_ms": round(max(latencies), 1) if latencies else 0.0}


async def large_batch_load(client, base, files, seconds):
    stop = time.monotonic() + seconds

    async def loop(index):
        sent = 0
        while time.monotonic() < stop:
            batch = [files[(sent + k) % len(files)] for k in range(32)]
            sent += 32
            parts = [("file", (n, d, "application/pdf")) for n, d in batch]
            await post(client, base, parts, f"large-{index}")

    await asyncio.gather(loop(0), loop(1))


async def run(args):
    files = pdf_files(args.folder)
    limits = httpx.Limits(max_connections=args.clients + 8)
    async with httpx.AsyncClient(limits=limits) as client:
        expected = await reference(client, args.base, files)
        alone = await probe(client, args.base, files, args.probe_seconds, user="probe-alone")
        load_task = asyncio.create_task(large_batch_load(client, args.base, files, args.probe_seconds + 5))
        await asyncio.sleep(1.0)
        under_load = await probe(client, args.base, files, args.probe_seconds, user="probe-under-load")
        await load_task
        counts = await integrity(client, args.base, files, expected, args.rounds, args.clients)
    return {"probe_alone": alone, "probe_during_large_batches": under_load, "integrity": counts,
            "reference_invoices": len(expected)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--folder", required=True)
    parser.add_argument("--rounds", type=int, default=40)
    parser.add_argument("--clients", type=int, default=8)
    parser.add_argument("--probe-seconds", type=float, default=60)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args))), flush=True)


if __name__ == "__main__":
    main()
