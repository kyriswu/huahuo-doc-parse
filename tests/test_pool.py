import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import orjson
import pytest

from service.config import Settings
from service.pool import WorkerPool, WorkerProcessExited


def test_native_abort_writes_fault_stack_and_job_page_context():
    # Exercise the real worker setup in an isolated process. No models or core
    # dumps are needed to verify diagnostics for native errors that bypass except.
    script = """
import os
import resource
import signal
from service import adapter
from service.pool import worker_main
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
class AbortingAdapter:
    def __init__(self, settings):
        self.quantized = []
    def parse(self, task):
        os.kill(os.getpid(), signal.SIGABRT)
class Connection:
    def send(self, value):
        pass
    def recv(self):
        return {'job_id': 'native-abort-test', 'input_index': 0, 'start': 17, 'end': 32}
    def close(self):
        pass
adapter.Adapter = AbortingAdapter
worker_main(Connection(), {'workers': 1, 'threads': 1, 'warmup': False}, [])
"""
    result = subprocess.run([sys.executable, "-u", "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == -signal.SIGABRT
    assert "job_id=native-abort-test" in result.stderr and "pages=17-32" in result.stderr
    assert "Fatal Python error: Aborted" in result.stderr and "in parse" in result.stderr


def worker(connection, settings, cpus):
    connection.send({"ready": True, "pid": os.getpid()})
    while True:
        task = connection.recv()
        if task.get("crash"):
            os._exit(7)
        if task.get("kill"):
            os.kill(os.getpid(), signal.SIGKILL)
        if task.get("invalid"):
            connection.send({"error": "ValueError", "code": "DOCUMENT_EXTRACTION_INPUT_INVALID",
                             "message": "Input document is invalid", "retryable": False, "stage": "input"})
            continue
        time.sleep(task.get("delay", 0))
        directory = Path(task["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        result = directory / "result.json"
        result.write_bytes(orjson.dumps({"pid": os.getpid(), "ok": True}))
        connection.send({"result_path": str(result)})


def configured(tmp_path, **values):
    return Settings(workers=values.pop("workers", 1), threads=1, warmup=False,
                    data_dir=tmp_path / "data", temp_dir=tmp_path / "temp", timeout_seconds=.5,
                    startup_timeout_seconds=10, **values)


async def wait_replacement(pool, previous):
    for _ in range(100):
        if pool.health()["ready"] and pool.slots[0]["info"]["pid"] != previous:
            return
        await asyncio.sleep(.02)
    raise AssertionError("Worker was not replaced")


async def test_known_input_rejection_keeps_the_warm_worker_and_preserves_its_code(tmp_path):
    pool = WorkerPool(configured(tmp_path), target=worker)
    await pool.start()
    try:
        pid = pool.slots[0]["info"]["pid"]
        with pytest.raises(RuntimeError) as raised:
            await pool.execute({"invalid": True}, asyncio.Event())
        assert raised.value.code == "DOCUMENT_EXTRACTION_INPUT_INVALID"
        assert pool.health()["ready"]
        result = await pool.execute({"directory": str(tmp_path / "good")}, asyncio.Event())
        assert result["pid"] == pid
    finally:
        await pool.close()


async def test_worker_timeout_is_replaced_and_next_work_succeeds(tmp_path):
    pool = WorkerPool(configured(tmp_path), target=worker)
    await pool.start()
    try:
        original = pool.slots[0]["info"]["pid"]
        with pytest.raises(TimeoutError):
            await pool.execute({"delay": 2, "directory": str(tmp_path / "slow")}, asyncio.Event())
        await wait_replacement(pool, original)
        result = await pool.execute({"directory": str(tmp_path / "good")}, asyncio.Event())
        assert result["ok"] and result["pid"] != original
    finally:
        await pool.close()


@pytest.mark.parametrize("failure,exit_code,signal_name", [({"crash": True}, 7, None),
                                                         ({"kill": True}, -signal.SIGKILL, "SIGKILL")])
async def test_native_crash_is_isolated_and_recovered(tmp_path, failure, exit_code, signal_name):
    pool = WorkerPool(configured(tmp_path), target=worker)
    await pool.start()
    try:
        original = pool.slots[0]["info"]["pid"]
        with pytest.raises(WorkerProcessExited) as raised:
            await pool.execute({**failure, "directory": str(tmp_path / "crash"),
                                "start": 17, "end": 32, "job_id": "test-job", "input_index": 0}, asyncio.Event())
        assert raised.value.details == {"worker_pid": original, "exit_code": exit_code, "signal": signal_name,
                                        "page_range": [17, 32], "job_id": "test-job", "input_index": 0}
        assert pool.health()["recent_worker_exits"] == [raised.value.details]
        assert "OOM" not in str(raised.value)
        await wait_replacement(pool, original)
        assert (await pool.execute({"directory": str(tmp_path / "good")}, asyncio.Event()))["ok"]
        assert pool.health()["recent_worker_exits"][0]["worker_pid"] == original
    finally:
        await pool.close()


async def test_crashing_worker_does_not_kill_an_independent_worker(tmp_path):
    pool = WorkerPool(configured(tmp_path, workers=2), target=worker)
    await pool.start()
    try:
        original = [slot["info"]["pid"] for slot in pool.slots]
        bad, good = await asyncio.gather(
            pool.execute({"crash": True, "directory": str(tmp_path / "crash")}, asyncio.Event()),
            pool.execute({"delay": .1, "directory": str(tmp_path / "good")}, asyncio.Event()),
            return_exceptions=True)
        assert isinstance(bad, WorkerProcessExited)
        assert good["ok"] and good["pid"] in original and good["pid"] != bad.details["worker_pid"]
    finally:
        await pool.close()


async def test_cancelling_one_job_does_not_kill_other_worker(tmp_path):
    pool = WorkerPool(configured(tmp_path, workers=2), target=worker)
    await pool.start()
    try:
        original = [slot["info"]["pid"] for slot in pool.slots]
        cancelled = asyncio.Event()
        first = asyncio.create_task(pool.execute({"delay": 2, "directory": str(tmp_path / "cancel")}, cancelled))
        await asyncio.sleep(.05)
        second = asyncio.create_task(pool.execute({"delay": .15, "directory": str(tmp_path / "other")}, asyncio.Event()))
        cancelled.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        result = await second
        assert result["ok"] and result["pid"] == original[1]
    finally:
        await pool.close()
