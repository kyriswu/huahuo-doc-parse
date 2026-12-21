"""Strict CPU-only configuration, including container-aware process sizing."""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def cpu_capacity() -> int:
    count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    paths = [("/sys/fs/cgroup/cpu.max", None),
             ("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "/sys/fs/cgroup/cpu/cpu.cfs_period_us")]
    for quota_path, period_path in paths:
        try:
            if period_path:
                quota, period = int(Path(quota_path).read_text()), int(Path(period_path).read_text())
            else:
                q, p = Path(quota_path).read_text().split()
                if q == "max":
                    continue
                quota, period = int(q), int(p)
            if quota > 0 and period > 0:
                count = min(count, max(1, math.floor(quota / period)))
        except (OSError, ValueError):
            continue
    return count


class ParseOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    table_mode: Literal["fast", "accurate", "off"] = "fast"
    ocr_enabled: bool = True
    export_images: bool = True
    native_fast_path: bool = False
    jpeg_quality: int = Field(default=85, ge=50, le=100)
    max_image_dimension: int = Field(default=4096, ge=256, le=8192)
    page_range: tuple[int, int] | None = None

    @model_validator(mode="after")
    def valid_range(self):
        if self.page_range and not 1 <= self.page_range[0] <= self.page_range[1]:
            raise ValueError("page_range must be an inclusive, 1-based [start, end]")
        return self


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DOCLING_", extra="ignore")
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    pod_uid: UUID | None = None
    node_name: str | None = Field(default=None, min_length=1, max_length=253)
    model_dir: Path = Path("models")
    data_dir: Path = Path("var")
    temp_dir: Path = Path("var/tmp")
    workers: int = Field(default=0, ge=0, le=8)
    threads: int = Field(default=0, ge=0, le=16)
    affinity: bool = False
    layout_batch_size: int = Field(default=8, ge=1, le=16)
    chunk_pages: int = Field(default=16, ge=1, le=128)
    table_mode: Literal["fast", "accurate", "off"] = "fast"
    filter_pdf_watermarks: bool = True
    ocr_min_image_area: float = Field(default=1024, ge=1)
    ocr_min_image_side: float = Field(default=16, ge=1)
    ocr_text_coverage: float = Field(default=0.5, gt=0, le=1)
    ocr_min_native_chars: int = Field(default=80, ge=1)
    ocr_dpi: int = Field(default=150, ge=72, le=300)
    precision: Literal["fp32", "int8"] = "fp32"
    timeout_seconds: float = Field(default=3000, gt=0)
    warmup: bool = True
    startup_timeout_seconds: float = Field(default=240, gt=0)
    max_jobs: int = Field(default=32, ge=1, le=1024)
    max_active_jobs: int = Field(default=4, ge=1, le=32)
    max_queued_chunks: int = Field(default=16, ge=1, le=256)
    max_files: int = Field(default=16, ge=1, le=128)
    max_pages: int = Field(default=2000, ge=1)
    max_file_bytes: int = Field(default=100 * 1024 * 1024, ge=1024)
    max_request_bytes: int = Field(default=200 * 1024 * 1024, ge=1024)
    max_result_bytes: int = Field(default=64 * 1024 * 1024, ge=1024)
    receipt_ttl_seconds: float = Field(default=300, ge=0.1)
    callback_concurrency: int = Field(default=4, ge=1, le=32)
    callback_timeout_seconds: float = Field(default=15, gt=0, le=120)
    callback_allowed_hosts: str = ""
    callback_retry_delays: tuple[float, float] = (1.0, 3.0)
    storage: Literal["local", "oss"] = "local"
    upload_concurrency: int = Field(default=4, ge=1, le=16)

    @model_validator(mode="after")
    def size_workers(self):
        if (self.pod_uid is None) != (self.node_name is None):
            raise ValueError("DOCLING_POD_UID and DOCLING_NODE_NAME must be configured together")
        capacity = cpu_capacity()
        if self.threads == 0:
            self.threads = min(2, capacity)
        if self.workers == 0:
            self.workers = min(4, max(1, capacity // self.threads))
        if self.workers * self.threads > capacity:
            raise ValueError(f"workers × threads exceeds the available {capacity} CPUs")
        if self.chunk_pages < self.layout_batch_size:
            raise ValueError("chunk_pages must be at least layout_batch_size")
        return self
