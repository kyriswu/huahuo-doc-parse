"""Ordered extraction batches, retained results, receipts and complete callbacks."""
from __future__ import annotations

import asyncio
import logging
import math
import shutil
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import orjson

from .adapter import MIMES
from .callbacks import post_pinned
from .config import ParseOptions
from .pool import WorkerProcessExited
from .errors import FileFailure, conversion_failure
from .inputs import validate_office_metadata

log = logging.getLogger("uvicorn.error")


def now():
    return datetime.now(timezone.utc).isoformat()


def batch_result(count, results=None, errors=None):
    results, errors = results or [], errors or []
    return {"summary": {"inputs": count, "results": len(results), "errors": len(errors),
                        "remote_urls": 0, "pages_crawled": 0, "documents_downloaded": 0},
            "results": results, "errors": errors}


@dataclass
class Job:
    id: str
    directory: Path
    files: list[dict]
    contexts: list[dict]
    options: ParseOptions
    target: object = None
    state: str = "queued"
    result_state: str = "pending"
    created_at: str = field(default_factory=now)
    queued_at: float = field(default_factory=time.perf_counter)
    queue_seconds: float = 0.0
    updated_at: str = field(default_factory=now)
    consumed_at: float | None = None
    result: dict | None = None
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    started: asyncio.Event = field(default_factory=asyncio.Event)
    callback: dict = field(default_factory=lambda: {"state": "not_requested", "attempts": 0})
    task: asyncio.Task | None = None
    delivery: asyncio.Task | None = None
    submit_before: int | None = None

    def status(self):
        return {"job_id": self.id, "state": self.state, "result_state": self.result_state,
                "created_at": self.created_at, "updated_at": self.updated_at,
                "result_cleared": self.result_state == "consumed", "callback": dict(self.callback),
                "event_id": str(uuid.uuid5(uuid.UUID(self.id), "extraction-result-v1"))}


class AdmissionFull(Exception):
    pass


class JobManager:
    def __init__(self, settings, pool, publisher):
        self.settings, self.pool, self.publisher = settings, pool, publisher
        self.jobs = {}
        self.submitting: set[str] = set()
        self.reservations = 0
        self.active = asyncio.Semaphore(settings.max_active_jobs)
        self.callbacks = asyncio.Semaphore(settings.callback_concurrency)
        self.sweeper = None
        self.closing = False

    def prune(self):
        expired = [key for key, job in self.jobs.items() if job.consumed_at is not None and
                   time.monotonic() - job.consumed_at >= self.settings.receipt_ttl_seconds and
                   (job.submit_before is None or time.time_ns() // 1_000_000 >= job.submit_before)]
        for key in expired:
            del self.jobs[key]

    def reserve(self):
        self.prune()
        retained = sum(job.result_state != "consumed" for job in self.jobs.values())
        # Receipts have a separate bound. No unconsumed job is evicted to admit work.
        if retained + self.reservations >= self.settings.max_jobs or len(self.jobs) >= max(1024, self.settings.max_jobs * 32):
            raise AdmissionFull
        self.reservations += 1

    def release(self):
        self.reservations -= 1

    def submit(self, directory, files, contexts, options, target=None, job_id=None, submit_before=None):
        job = Job(job_id or str(uuid.uuid4()), directory, files, contexts, options, target,
                  submit_before=submit_before)
        if target:
            job.callback["state"] = "pending"
        self.jobs[job.id] = job
        self.release()
        job.task = asyncio.create_task(self._run(job), name="job-" + job.id)
        return job

    def get(self, key):
        self.prune()
        return self.jobs.get(key)

    async def _publish_pages(self, pages, context, source_name):
        images, uploaded = [], []
        batch, digests = [], set()

        async def flush():
            # Drain uploads already started before cleaning up the job directory.
            pending = asyncio.gather(*(self.publisher.publish(asset, context, source_name)
                                       for _, asset in batch), return_exceptions=True)
            try:
                results = await asyncio.shield(pending)
            except asyncio.CancelledError:
                await pending
                raise
            for (page, asset), result in zip(batch, results, strict=True):
                if isinstance(result, BaseException):
                    raise result
                image, receipt, tag = result
                page["content"] = page["content"].replace(asset["token"], tag)
                page["image_indices"].append(len(images))
                images.append(image)
                uploaded.append(receipt)
            batch.clear()
            digests.clear()

        for page in pages:
            page["image_indices"] = []
            for asset in page.pop("assets"):
                digest = asset["sha256"]
                # An asset hash has one receipt row. Keep repeated occurrences
                # ordered while publishing distinct resources in parallel.
                if len(batch) == self.settings.upload_concurrency or digest in digests:
                    await flush()
                batch.append((page, asset))
                digests.add(digest)
        if batch:
            await flush()
        return images, uploaded

    async def _extract_file(self, job, source, context, index):
        began = time.perf_counter()
        options = job.options
        total_pages = source["page_count"]
        if source["suffix"] in {".docx", ".xlsx", ".pptx"}:
            await asyncio.to_thread(validate_office_metadata, source["path"])
        first, last = options.page_range or (1, total_pages)
        if source["suffix"] != ".pdf" and options.page_range:
            raise FileFailure("INPUT_INVALID", "page_range is supported only for PDF inputs")
        if last > total_pages:
            raise FileFailure("INPUT_INVALID", "page_range exceeds the input's page count")
        ranges = [(a, min(last, a + self.settings.chunk_pages - 1)) for a in range(first, last + 1, self.settings.chunk_pages)] if source["suffix"] == ".pdf" else [(first, last)]
        pending, outputs = set(), []
        stop = asyncio.Event()

        async def relay_cancel():
            await job.cancelled.wait()
            stop.set()

        relay = asyncio.create_task(relay_cancel())
        iterator = iter(ranges)

        def enqueue(bounds):
            start, end = bounds
            task = {"path": source["path"], "directory": str(job.directory / f"parsed-{index}-{start}"),
                    "start": start, "end": end, "options": options.model_dump(),
                    "job_id": job.id, "input_index": index}
            return asyncio.create_task(self.pool.execute(task, stop))

        try:
            for _ in range(min(self.settings.workers, len(ranges))):
                pending.add(enqueue(next(iterator)))
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                # Resolve all finished futures before scheduling another window.
                outputs.extend(await asyncio.gather(*done))
                for _ in done:
                    bounds = next(iterator, None)
                    if bounds is not None:
                        pending.add(enqueue(bounds))
            parse_wall_seconds = time.perf_counter() - began
            pages = sorted((p for output in outputs for p in output["pages"]), key=lambda p: p["page_number"])
            require_page_set = source["suffix"] in {".pdf", ".pptx"}
            expected = list(range(first, last + 1)) if require_page_set else None
            if expected is not None and [p["page_number"] for p in pages] != expected:
                raise RuntimeError("Parsed page set does not match the requested range")
            publish_began = time.perf_counter()
            try:
                images, uploaded = await self._publish_pages(pages, context, source["name"])
            except FileFailure:
                raise
            except Exception as error:
                raise FileFailure("STORAGE_FAILED") from error
            publish_wall_seconds = time.perf_counter() - publish_began if images else 0.0
            tables = [table for page in pages for table in page["tables"]]
            if source["suffix"] in {".md", ".txt"}:
                content = pages[0]["content"]
            else:
                content = "\n\n".join(p["content"].strip() for p in pages).rstrip() + "\n"
            metric_keys = ("ocr_calls", "ocr_regions", "layout_pages", "native_fast_pages", "restored_pdf_formulas", "seconds")
            metrics = {key: sum(output["metrics"].get(key, 0) for output in outputs) for key in metric_keys}
            chunk_queues = [output["metrics"].get("queue_seconds", 0) for output in outputs]
            rejections = Counter()
            for output in outputs:
                rejections.update(output["metrics"].get("native_rejections", {}))
            upload_ms = sorted(receipt["upload_ms"] for receipt in uploaded if "upload_ms" in receipt)
            upload_latency = ({f"p{percentile}": upload_ms[math.ceil(len(upload_ms) * percentile / 100) - 1]
                               for percentile in (50, 95)} if upload_ms else {})
            metrics.update(chunks=len(outputs), workers=self.settings.workers, threads_per_worker=self.settings.threads,
                           worker_pids=sorted({o["metrics"]["worker_pid"] for o in outputs if "worker_pid" in o["metrics"]}),
                           peak_worker_rss_mib=max(o["metrics"].get("peak_rss_mib", 0) for o in outputs),
                           pipeline_seconds={name: sum(o["metrics"].get("pipeline_seconds", {}).get(name, 0) for o in outputs)
                                             for name in {k for o in outputs for k in o["metrics"].get("pipeline_seconds", {})}},
                           layout_batch_size=self.settings.layout_batch_size, table_mode=options.table_mode,
                           precision=self.settings.precision, wall_seconds=time.perf_counter() - began,
                           parse_wall_seconds=parse_wall_seconds, publish_wall_seconds=publish_wall_seconds,
                           job_queue_seconds=job.queue_seconds, chunk_queue_max_seconds=max(chunk_queues, default=0),
                           native_rejections=dict(rejections), oss_upload_ms=upload_latency,
                           quantized=next((o["metrics"].get("quantized") for o in outputs if o["metrics"].get("quantized")), []))
            log.info("Docling extraction finished job_id=%s input_index=%s pages=%s images=%s metrics=%s",
                     job.id, index, len(pages), len(images), orjson.dumps(metrics).decode())
            ocr_used = metrics["ocr_calls"] > 0
            method = "mixed" if ocr_used else "native"
            return {"content": content, "mime_type": MIMES[source["suffix"]], "content_format": "kb-markdown-v1",
                **context, "input_index": index, "extraction_method": method,
                "metadata": {"output_format": "markdown", "ocr_used": ocr_used,
                             "extraction_duration_ms": metrics["wall_seconds"] * 1000,
                             "pages": {"total_count": total_pages, "returned_count": len(pages), "unit_type": "page"},
                             "additional": {"source_index": index, "source_uri": source["name"],
                                            "engine": "docling-cpu", "metrics": metrics}},
                "pages": pages, "tables": tables, "images": images,
                "processing_warnings": [warning for p in pages for warning in p.get("processing_warnings", [])],
                "counts": {"pages": len(pages), "tables": len(tables), "images": len(images)},
                "kb": {"version": 1, "uploaded_resources": uploaded, "dedicated_tags": ["KBIMAGE"],
                       "tables_format": "markdown", "capability_gaps": ["No formula OCR or picture description"]}}
        finally:
            stop.set()
            relay.cancel()
            for task in pending:
                task.cancel()
            await asyncio.gather(relay, *pending, return_exceptions=True)

    async def _run(self, job):
        job.started.set()
        try:
            async with self.active:
                if job.cancelled.is_set():
                    raise asyncio.CancelledError
                job.queue_seconds = time.perf_counter() - job.queued_at
                job.state, job.updated_at = "running", now()

                async def one(index):
                    try:
                        value = await self._extract_file(job, job.files[index], job.contexts[index], index)
                        return value, None
                    except WorkerProcessExited as error:
                        return None, error.as_error(index)
                    except Exception as error:
                        failure = conversion_failure(error)
                        log.warning("Document file failed job_id=%s input_index=%s code=%s stage=%s",
                                    job.id, index, failure.code, failure.stage)
                        return None, failure.as_error(index)

                values = await asyncio.gather(*(one(i) for i in range(len(job.files))))
                job.result = batch_result(len(job.files), [value for value, _ in values if value is not None],
                                          [error for _, error in values if error is not None])
                if len(orjson.dumps(job.result)) > self.settings.max_result_bytes:
                    failure = FileFailure("LIMIT_EXCEEDED")
                    job.result = batch_result(len(job.files), errors=[failure.as_error(i) for i in range(len(job.files))])
                job.state = "completed"
        except asyncio.CancelledError:
            job.cancelled.set()
            job.state = "cancelled"
            job.result = batch_result(len(job.files), errors=[{"error": "Cancelled", "message": "Extraction was cancelled"}])
        except Exception:
            logging.getLogger(__name__).exception("Extraction batch failed job_id=%s", job.id)
            job.state = "failed"
            job.result = batch_result(len(job.files), errors=[{"error": "ExtractionFailed", "message": "Extraction failed"}])
        finally:
            job.result_state, job.updated_at = "available", now()
            await asyncio.to_thread(shutil.rmtree, job.directory, True)
            job.done.set()
            if job.target and not self.closing:
                job.delivery = asyncio.create_task(self._deliver(job), name="callback-" + job.id)

    def consume(self, job, reason):
        if job.result_state == "consumed":
            return job.status()
        if job.result_state != "available":
            raise ValueError("Extraction result is not ready")
        job.result, job.result_state, job.consumed_at = None, "consumed", time.monotonic()
        job.updated_at = now()
        current = asyncio.current_task()
        if job.delivery and job.delivery is not current:
            job.delivery.cancel()
        if reason != "callback" and job.target and job.callback["state"] != "delivered":
            job.callback["state"] = "stopped"
        return job.status()

    async def _deliver(self, job):
        event = {"event": "extraction." + job.state, **job.status(), "result": job.result}
        body = orjson.dumps(event)
        for attempt in range(3):
            if job.result_state != "available":
                return
            if attempt:
                job.callback["state"] = "retrying"
                await asyncio.sleep(self.settings.callback_retry_delays[attempt - 1])
            async with self.callbacks:
                if job.result_state != "available":
                    return
                job.callback.update(state="delivering", attempts=attempt + 1)
                try:
                    status = await post_pinned(job.target, body, event["event_id"], self.settings.callback_timeout_seconds, job.id)
                except (OSError, ValueError):
                    status = None
                job.callback["last_status"] = status
                if status is not None and 200 <= status < 300:
                    if job.result_state == "available":
                        job.callback["state"] = "delivered"
                        self.consume(job, "callback")
                    return
        if job.result_state == "available":
            job.callback["state"] = "failed"

    def cancel(self, job):
        if job.state in {"queued", "running"}:
            job.cancelled.set()
            async def cancel_started():
                # Cancelling an asyncio task before its first instruction skips
                # its finally block. Wait for that entry so receipts are finalized.
                await job.started.wait()
                if not job.done.is_set():
                    job.task.cancel()
            asyncio.create_task(cancel_started())
        return job.status()

    async def start(self):
        async def sweep():
            while True:
                await asyncio.sleep(min(30, self.settings.receipt_ttl_seconds))
                self.prune()
        self.sweeper = asyncio.create_task(sweep())

    async def close(self):
        self.closing = True
        tasks = []
        for job in self.jobs.values():
            job.cancelled.set()
            for task in (job.task, job.delivery):
                if task:
                    task.cancel()
                    tasks.append(task)
        if self.sweeper:
            self.sweeper.cancel()
            tasks.append(self.sweeper)
        await asyncio.gather(*tasks, return_exceptions=True)
