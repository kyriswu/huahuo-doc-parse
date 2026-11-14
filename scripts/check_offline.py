#!/usr/bin/env python3
"""Run inside a network-disabled image with /fixtures mounted read-only."""
import argparse
import json
import platform
import tempfile
from pathlib import Path

from service.adapter import Adapter
from service.config import ParseOptions, Settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--emulated", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    adapter = Adapter(settings)
    with tempfile.TemporaryDirectory(dir=settings.temp_dir) as directory:
        directory = Path(directory)
        adapter.warm(directory)
        parsed = adapter.parse({"path": "/fixtures/native.pdf", "directory": str(directory / "native"),
            "start": 1, "end": 2, "options": ParseOptions(export_images=False).model_dump()})
        assert parsed["metrics"]["ocr_calls"] == 0
        assert "Native ALPHA page 2" in parsed["pages"][1]["content"]
        table = adapter.parse({"path": "/fixtures/table.pdf", "directory": str(directory / "table"),
            "start": 1, "end": 1, "options": ParseOptions(export_images=False).model_dump()})
        assert table["pages"][0]["tables"][0]["cells"][1] == ["Apples", "12", "24"]
    import torch
    import onnxruntime as ort
    assert torch.version.cuda is None and "CUDAExecutionProvider" not in ort.get_available_providers()
    print(json.dumps({"success": True, "architecture": platform.machine(), "emulated": args.emulated,
        "network": "disabled_by_docker", "warmup_ocr_recognized": "ALPHA", "native_ocr_calls": 0,
        "table_first_data_row": table["pages"][0]["tables"][0]["cells"][1],
        "torch": torch.__version__, "torch_cuda": torch.version.cuda,
        "onnxruntime": ort.__version__, "available_providers": ort.get_available_providers(),
        "precision": settings.precision, "quantized": adapter.quantized}))


if __name__ == "__main__":
    main()
