"""Isolation of parsing workers: timeouts, crashes, cancellation and bounded concurrency.

These tests start real worker processes. The target below stands in for the PDF parser, so each behaviour can
be triggered on purpose. It is module-level so that spawned workers can import it.
"""

import asyncio
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor

import pytest

from app.infrastructure.pdf.rcl_extraction_worker import WorkerPool


def behaviour(job: bytes) -> dict:
    if job == b"crash":
        os._exit(3)
    if job.startswith(b"sleep:"):
        time.sleep(float(job[len(b"sleep:"):]))
        return {"ok": True, "payload": "slept"}
    return {"ok": True, "payload": job.decode()}


def test_a_parse_returns_its_result():
    pool = WorkerPool(2, target=behaviour)
    try:
        assert asyncio.run(pool.run(b"hello", 10)) == {"ok": True, "payload": "hello"}
    finally:
        pool.shutdown()


def test_a_stuck_parse_times_out_and_the_next_document_is_not_blocked():
    pool = WorkerPool(1, target=behaviour)
    try:
        started = time.monotonic()
        stuck = asyncio.run(pool.run(b"sleep:30", 0.5))
        assert stuck["code"] == "DOCUMENT_TIMEOUT"
        assert time.monotonic() - started < 10  # the 30 s parse was killed, not awaited

        quick = asyncio.run(pool.run(b"after", 10))
        assert quick == {"ok": True, "payload": "after"}
        assert pool.snapshot()["restarts"] == 1
    finally:
        pool.shutdown()


def test_a_crashing_worker_is_reported_and_replaced():
    pool = WorkerPool(1, target=behaviour)
    try:
        crashed = asyncio.run(pool.run(b"crash", 10))
        assert crashed["code"] == "EXTRACTION_UNAVAILABLE"
        assert asyncio.run(pool.run(b"after", 10))["payload"] == "after"
        assert pool.snapshot()["restarts"] == 1
    finally:
        pool.shutdown()


def test_cancelling_a_request_kills_its_worker_and_frees_the_slot():
    pool = WorkerPool(1, target=behaviour)

    async def scenario():
        task = asyncio.create_task(pool.run(b"sleep:30", 60))
        await asyncio.sleep(0.5)  # give the worker time to start the parse
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await pool.run(b"after", 10)

    try:
        started = time.monotonic()
        assert asyncio.run(scenario())["payload"] == "after"
        assert time.monotonic() - started < 20  # the 30 s parse did not run to completion
        assert pool.snapshot()["restarts"] == 1
    finally:
        pool.shutdown()


def test_no_more_documents_run_at_once_than_there_are_workers():
    pool = WorkerPool(2, target=behaviour)

    async def scenario():
        started = time.monotonic()
        results = await asyncio.gather(*(pool.run(b"sleep:0.5", 10) for _ in range(4)))
        return time.monotonic() - started, results

    try:
        elapsed, results = asyncio.run(scenario())
        assert all(result["ok"] for result in results)
        assert elapsed >= 0.95  # four 0.5 s parses on two workers take at least two rounds
    finally:
        pool.shutdown()


def test_for_comparison_a_process_pool_slot_stays_held_by_a_long_task():
    """Why the custom pool exists: a process pool cannot release a slot that is still parsing."""
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        pool.submit(behaviour, b"sleep:2")
        started = time.monotonic()
        quick = pool.submit(behaviour, b"after")
        assert quick.result(timeout=30)["payload"] == "after"
        assert time.monotonic() - started >= 1.0  # the second document waited behind the first
