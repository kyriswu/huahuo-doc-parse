"""Bounded persistent spawn workers, with isolated cancellation/crash replacement."""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import multiprocessing as mp
import os
import platform
import signal
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import orjson

from .config import Settings
from .errors import FileFailure, conversion_failure

log = logging.getLogger(__name__)


class WorkerProcessExited(RuntimeError):
    """A worker closed its result pipe; retain evidence before replacement."""
    def __init__(self, pid, exit_code, task):
        name = None
        if exit_code is not None and exit_code < 0:
            try:
                name = signal.Signals(-exit_code).name
            except ValueError:
                name = f"SIGNAL_{-exit_code}"
        self.details = {"worker_pid": pid, "exit_code": exit_code, "signal": name,
                        "page_range": [task.get("start"), task.get("end")],
                        "job_id": task.get("job_id"), "input_index": task.get("input_index")}
        super().__init__(f"CPU worker {pid} closed its result channel while processing pages "
                         f"{task.get('start')}-{task.get('end')}; exit_code={exit_code}, signal={name}. "
                         "Inspect the server worker/fault logs; the exit reason is not inferred from EOF.")

    def as_error(self, input_index):
        return {"input_index": input_index, "error": type(self).__name__,
                "message": str(self), "worker": dict(self.details),
                "code": "DOCUMENT_EXTRACTION_WORKER_EXITED", "stage": "worker", "retryable": True}


def worker_main(connection, values, cpus):
    # Native SIGSEGV/SIGABRT bypass Python's try/except. Capture the Python call
    # stacks on stderr and correlate them with the last page range logged below.
    faulthandler.enable(all_threads=True)
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    boot_started = time.monotonic()
    settings = Settings.model_validate(values)
    if cpus:
        os.sched_setaffinity(0, cpus)
    # These are set before importing Torch/NumPy/ORT in the spawned process.
    for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[name] = str(settings.threads)
    os.environ.update(CUDA_VISIBLE_DEVICES="", TOKENIZERS_PARALLELISM="false",
                      HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    try:
        from importlib.metadata import version
        from .adapter import Adapter
        import torch
        import onnxruntime as ort
        if torch.version.cuda is not None or "CUDAExecutionProvider" in ort.get_available_providers():
            raise RuntimeError("GPU-enabled dependencies are not allowed in this CPU image")
        began = time.monotonic()
        adapter = Adapter(settings)
        loaded_at = time.monotonic()
        if settings.warmup:
            with tempfile.TemporaryDirectory(prefix="docling-warm-", dir=settings.temp_dir) as directory:
                adapter.warm(Path(directory))
        connection.send({"ready": True, "pid": os.getpid(), "threads": settings.threads,
            "inter_op_threads": torch.get_num_interop_threads(), "affinity": sorted(os.sched_getaffinity(0)),
            "warmup": settings.warmup, "load_seconds": time.monotonic() - began, "provider": "cpu",
            "import_seconds": began - boot_started, "initialization_seconds": loaded_at - began,
            "warmup_seconds": time.monotonic() - loaded_at if settings.warmup else 0.0,
            "startup_seconds": time.monotonic() - boot_started,
            "architecture": platform.machine(), "cpu_capability": torch.backends.cpu.get_cpu_capability(),
            "precision": settings.precision, "quantized": adapter.quantized,
            "versions": {p: version(p) for p in ("docling", "torch", "onnxruntime", "pypdfium2")}})
        while True:
            task = connection.recv()
            if task is None:
                return
            try:
                log.info("CPU worker started job_id=%s input_index=%s pid=%s pages=%s-%s",
                         task.get("job_id"), task.get("input_index"), os.getpid(), task.get("start"), task.get("end"))
                output = adapter.parse(task)
                output["metrics"]["worker_pid"] = os.getpid()
                target = Path(task["directory"]) / "result.json"
                encoded = orjson.dumps(output, option=orjson.OPT_SERIALIZE_NUMPY)
                if len(encoded) > settings.max_result_bytes:
                    raise FileFailure("LIMIT_EXCEEDED")
                target.write_bytes(encoded)
                connection.send({"result_path": str(target)})
                log.info("CPU worker completed job_id=%s input_index=%s pid=%s pages=%s-%s",
                         task.get("job_id"), task.get("input_index"), os.getpid(), task.get("start"), task.get("end"))
            except Exception as error:
                log.exception("Parse worker failed (%s) job_id=%s input_index=%s pid=%s pages=%s-%s",
                              type(error).__name__, task.get("job_id"), task.get("input_index"),
                              os.getpid(), task.get("start"), task.get("end"))
                connection.send(conversion_failure(error).wire())
    except (EOFError, BrokenPipeError):
        pass
    except Exception as error:
        log.exception("Parse worker startup failed (%s)", type(error).__name__)
        try:
            connection.send({"error": type(error).__name__, "message": "CPU worker initialization failed"})
        except (BrokenPipeError, OSError):
            pass
    finally:
        connection.close()


@dataclass
class Work:
    task: dict
    future: asyncio.Future
    cancelled: asyncio.Event
    enqueued_at: float


class WorkerPool:
    def __init__(self, settings: Settings, target=worker_main):
        self.settings = settings
        self.target = target
        self.context = mp.get_context("spawn")
        self.queue = asyncio.Queue(maxsize=settings.max_queued_chunks)
        self.slots = [dict(process=None, connection=None, ready=False, info={}) for _ in range(settings.workers)]
        self.runners = []
        self.stopping = False
        self.recent_worker_exits = deque(maxlen=16)

    async def _start(self, index):
        slot = self.slots[index]
        cpus = []
        if self.settings.affinity:
            allowed = sorted(os.sched_getaffinity(0))
            first = index * self.settings.threads
            cpus = allowed[first:first + self.settings.threads]
        parent, child = self.context.Pipe()
        process = self.context.Process(target=self.target, args=(child, self.settings.model_dump(mode="json"), cpus), daemon=True)
        slot.update(process=process, connection=parent, ready=False)
        process.start()
        child.close()
        try:
            info = await asyncio.wait_for(asyncio.to_thread(parent.recv), self.settings.startup_timeout_seconds)
            if not info.get("ready"):
                raise RuntimeError(info.get("message", "Worker did not initialize"))
            slot.update(ready=True, info=info)
        except BaseException:
            await self._stop(index)
            raise

    async def _stop(self, index):
        slot = self.slots[index]
        slot["ready"] = False
        process = slot["process"]
        if process:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 5)
            if process.is_alive():
                process.kill()
                await asyncio.to_thread(process.join, 5)
            process.close()
        if slot["connection"]:
            slot["connection"].close()
        slot.update(process=None, connection=None)

    async def start(self):
        began = time.monotonic()
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings.temp_dir.mkdir(parents=True, exist_ok=True)
        try:
            await asyncio.gather(*(self._start(i) for i in range(len(self.slots))))
        except BaseException:
            await self.close()
            raise
        self.runners = [asyncio.create_task(self._run(i), name=f"parse-worker-{i}") for i in range(len(self.slots))]
        logging.getLogger("uvicorn.error").info("CPU pool ready workers=%s startup_seconds=%.3f",
+                                                len(self.slots), time.monotonic() - began)

    async def execute(self, task, cancelled):
        if self.stopping or cancelled.is_set():
            raise asyncio.CancelledError
        future = asyncio.get_running_loop().create_future()
        work = Work(task, future, cancelled, time.perf_counter())
        try:
            await self.queue.put(work)
            return await future
        except asyncio.CancelledError:
            future.cancel()
            raise

    async def _record_exit(self, index, task):
        process = self.slots[index]["process"]
        # EOF can arrive just before waitpid observes the exit. Inspect it before
        # _stop(), whose own SIGTERM/SIGKILL would otherwise falsify the cause.
        if process is not None and process.exitcode is None:
            await asyncio.to_thread(process.join, .5)
        error = WorkerProcessExited(process.pid if process else None,
                                    process.exitcode if process else None, task)
        self.recent_worker_exits.append(dict(error.details))
        log.error("CPU worker result channel closed: %s", orjson.dumps(error.details).decode())
        return error

    async def _run(self, index):
        while not self.stopping:
            work = await self.queue.get()
            received = cancelled = None
            replace = False
            try:
                if work.future.cancelled() or work.cancelled.is_set():
                    continue
                slot = self.slots[index]
                if not slot["ready"]:
                    await self._start(index)
                queue_seconds = time.perf_counter() - work.enqueued_at
                slot["connection"].send(work.task)
                received = asyncio.create_task(asyncio.to_thread(slot["connection"].recv))
                cancelled = asyncio.create_task(work.cancelled.wait())
                done, _ = await asyncio.wait((received, cancelled), timeout=self.settings.timeout_seconds,
                                             return_when=asyncio.FIRST_COMPLETED)
                if cancelled in done or work.future.cancelled():
                    replace = True
                    if not work.future.done():
                        work.future.cancel()
                elif received not in done:
                    replace = True
                    raise TimeoutError("Document chunk exceeded the CPU worker timeout")
                else:
                    message = received.result()
                    if "error" in message:
                        failure = FileFailure.from_worker(message)
                        # These two codes are emitted only at a safe input or
                        # completed-result boundary. The initialized models
                        # remain usable; ambiguous conversion failures still reset.
                        replace = failure.kind not in {"INPUT_INVALID", "LIMIT_EXCEEDED"}
                        if not work.future.done():
                            work.future.set_exception(failure)
                        continue
                    output = orjson.loads(await asyncio.to_thread(Path(message["result_path"]).read_bytes))
                    if "metrics" in output:
                        output["metrics"]["queue_seconds"] = queue_seconds
                    if not work.future.done():
                        work.future.set_result(output)
            except asyncio.CancelledError:
                if not work.future.done():
                    work.future.cancel()
                raise
            except (EOFError, BrokenPipeError, ConnectionResetError):
                replace = True
                error = await self._record_exit(index, work.task)
                if not work.future.done():
                    work.future.set_exception(error)
            except Exception as error:
                replace = True
                if not work.future.done():
                    work.future.set_exception(error)
            finally:
                if cancelled:
                    cancelled.cancel()
                if replace or self.stopping:
                    await self._stop(index)
                    if received:
                        await asyncio.gather(received, return_exceptions=True)
                    if not self.stopping:
                        try:
                            await self._start(index)
                        except Exception:
                            log.exception("CPU worker replacement failed; next task will retry")
                self.queue.task_done()

    def health(self):
        return {"ready": not self.stopping and all(slot["ready"] and slot["process"] and slot["process"].is_alive() for slot in self.slots),
                "queued_chunks": self.queue.qsize(),
                "workers": [{**slot["info"], "ready": bool(slot["ready"] and slot["process"] and slot["process"].is_alive())}
                            for slot in self.slots],
                "recent_worker_exits": list(self.recent_worker_exits)}

    async def close(self):
        self.stopping = True
        for runner in self.runners:
            runner.cancel()
        await asyncio.gather(*self.runners, return_exceptions=True)
        await asyncio.gather(*(self._stop(i) for i in range(len(self.slots))))
        while not self.queue.empty():
            work = self.queue.get_nowait()
            work.future.cancel()
            self.queue.task_done()
