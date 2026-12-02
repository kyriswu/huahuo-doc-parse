#!/usr/bin/env python3
"""Fetch pinned, public CPU models once; runtime uses only verified local files."""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import urllib.request
from pathlib import Path

HERON_REV = "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"
TABLE_REV = "fc0f2d45e2218ea24bce5045f58a389aed16dc23"


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()


def artifacts():
    for name in ("config.json", "preprocessor_config.json", "model.safetensors", "README.md"):
        yield (f"docling-project--docling-layout-heron/{name}",
               f"https://huggingface.co/docling-project/docling-layout-heron/resolve/{HERON_REV}/{name}")
    for mode in ("fast", "accurate"):
        for name in (f"tableformer_{mode}.safetensors", "tm_config.json"):
            relative = f"model_artifacts/tableformer/{mode}/{name}"
            yield (f"docling-project--docling-models/{relative}",
                   f"https://huggingface.co/docling-project/docling-models/resolve/{TABLE_REV}/{relative}")
    for relative in ("onnx/PP-OCRv4/det/ch_PP-OCRv4_det_infer.onnx",
                     "onnx/PP-OCRv4/cls/ch_ppocr_mobile_v2.0_cls_infer.onnx",
                     "onnx/PP-OCRv4/rec/ch_PP-OCRv4_rec_infer.onnx",
                     "paddle/PP-OCRv4/rec/ch_PP-OCRv4_rec_infer/ppocr_keys_v1.txt",
                     "resources/fonts/FZYTK.TTF"):
        local = relative.replace("resources/fonts/", "fonts/")
        yield (f"RapidOcr/{local}",
               f"https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.5.0/{relative}")


def verify(root: Path, manifest: Path):
    records = json.loads(manifest.read_text())["files"]
    if not records:
        raise ValueError("Empty model manifest")
    expected = {relative for relative, _ in artifacts()}
    if {r["path"] for r in records} != expected:
        raise ValueError("Model manifest has an unexpected artifact set")
    for record in records:
        path = root / record["path"]
        if not path.is_file() or path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
            raise ValueError(f"Model checksum mismatch: {record['path']}")
    return records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("models"))
    parser.add_argument("--manifest", type=Path, default=Path("model-manifest.json"))
    parser.add_argument("--reuse", type=Path, help="Optional existing artifact root; always verified")
    parser.add_argument("--huggingface-mirror", action="store_true", help="Download Hugging Face files via hf-mirror.com")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if args.verify:
        print(f"Verified {len(verify(args.output, args.manifest))} model artifacts")
        return
    pinned = {x["path"]: x for x in json.loads(args.manifest.read_text())["files"]} if args.manifest.exists() else {}
    records = []
    for relative, url in artifacts():
        path = args.output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            tmp = path.with_suffix(path.suffix + ".part")
            candidate = args.reuse / relative if args.reuse else None
            if candidate and candidate.is_file():
                shutil.copyfile(candidate, tmp)
            else:
                print(f"Downloading {relative}", flush=True)
                download_url = url
                if args.huggingface_mirror and url.startswith("https://huggingface.co/"):
                    download_url = url.replace("https://huggingface.co/", "https://hf-mirror.com/", 1)
                with urllib.request.urlopen(download_url, timeout=90) as response, tmp.open("wb") as stream:
                    shutil.copyfileobj(response, stream, 1024 * 1024)
            tmp.replace(path)
        record = {"path": relative, "url": url, "bytes": path.stat().st_size, "sha256": sha256(path)}
        if relative in pinned and record != pinned[relative]:
            raise ValueError(f"Downloaded artifact does not match pinned manifest: {relative}")
        records.append(record)
    args.manifest.write_text(json.dumps({"heron_revision": HERON_REV, "table_revision": TABLE_REV,
                                        "rapidocr_revision": "v3.5.0", "files": records}, indent=2) + "\n")
    verify(args.output, args.manifest)
    print(f"Verified {len(records)} model artifacts", flush=True)


if __name__ == "__main__":
    main()
