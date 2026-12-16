#!/usr/bin/env python3
"""Real local/offline HTTP extraction checks. No external callbacks or OSS writes."""
from __future__ import annotations

import argparse
import json
import re
import time
import uuid
from pathlib import Path
from xml.etree import ElementTree

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:18126")
    parser.add_argument("--fixtures", type=Path, default=Path("verification/fixtures"))
    parser.add_argument("--output", type=Path, default=Path("verification/smoke"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    run = str(uuid.uuid4())
    report = {"parse_run_id": run, "base_url": args.url, "real_models": True, "external_callbacks": False, "cases": []}
    with httpx.Client(base_url=args.url, timeout=240, trust_env=False) as client:
        ready = client.get("/ready")
        ready.raise_for_status()
        report["workers"] = ready.json()["workers"]
        report["info"] = client.get("/info").json()

        def extract(name, config=None, label=None):
            context = {"source_resource_id": str(uuid.uuid5(uuid.NAMESPACE_URL, name)), "parse_run_id": run}
            began = time.monotonic()
            with (args.fixtures / name).open("rb") as stream:
                response = client.post("/extract", files=[("files", (name, stream, "application/octet-stream"))],
                    data={"file_contexts": json.dumps([context]), "config": json.dumps(config or {})})
            response.raise_for_status()
            payload = response.json()
            (args.output / ((label or name) + ".json")).write_text(json.dumps(payload, ensure_ascii=False, indent=2))
            assert payload["summary"]["errors"] == 0, payload["errors"]
            value = payload["results"][0]
            case = {"name": label or name, "wall_seconds": time.monotonic() - began,
                    "counts": value["counts"], "metrics": value["metadata"]["additional"]["metrics"]}
            report["cases"].append(case)
            print(json.dumps(case), flush=True)
            return value

        native = extract("native.pdf")
        assert "Native ALPHA page 1" in native["content"] and "Native ALPHA page 2" in native["content"]
        assert native["metadata"]["additional"]["metrics"]["ocr_calls"] == 0
        assert native["counts"]["images"] == 0
        fast = extract("native.pdf", {"native_fast_path": True}, "native-rules")
        assert fast["metadata"]["additional"]["metrics"]["layout_pages"] == 0
        assert "Native ALPHA page 2" in fast["content"]
        for name, expected in (("mixed.pdf", "OMEGA"), ("scanned.pdf", "BETA")):
            value = extract(name)
            assert expected in value["content"], value["content"]
            assert value["metadata"]["additional"]["metrics"]["ocr_calls"] == 1
            assert value["counts"]["images"] == 1
            tags = re.findall(r"<KBIMAGE\b.*?</KBIMAGE>", value["content"], re.S)
            assert len(tags) == 1
            tag = ElementTree.fromstring(tags[0])
            assert expected in tag.text and tag.attrib["uuid"] == value["images"][0]["uuid"]
            resource = client.get("/resources/" + tag.attrib["uuid"])
            resource.raise_for_status()
            assert resource.content.startswith(b"\xff\xd8")
        for mode in ("fast", "off", "accurate"):
            value = extract("table.pdf", {"table_mode": mode}, "table-" + mode)
            assert "Apples" in value["content"] and "Pears" in value["content"]
            if mode != "off":
                assert value["counts"]["tables"] >= 1
                assert value["tables"][0]["cells"][1] == ["Apples", "12", "24"]
        for name, expected in (("native.docx", "原生中文段落"), ("native.pptx", "PPTX"),
                               ("native.html", "完整原生段落"), ("native.txt", "完整原生文本"),
                               ("native.csv", "Apple"), ("native.xlsx", "Apple")):
            value = extract(name)
            assert expected in value["content"]
        for name, count in (("picture.png", 1), ("two-pages.tiff", 2)):
            value = extract(name)
            assert "OMEGA" in value["content"]
            assert value["metadata"]["additional"]["metrics"]["ocr_calls"] == count
            assert value["counts"]["pages"] == count and value["counts"]["images"] == count
        for name in ("mixed.pdf", "native.docx"):
            value = extract(name, {"export_images": False}, name + "-no-export")
            assert "OMEGA" in value["content"] and value["counts"]["images"] == 0
            assert value["metadata"]["additional"]["metrics"]["ocr_calls"] == 1
        value = extract("mixed.pdf", {"ocr_enabled": False}, "mixed-no-ocr")
        assert "DELTA" in value["content"] and "OMEGA" not in value["content"]
        assert value["metadata"]["additional"]["metrics"]["ocr_calls"] == 0
        value = extract("native.pdf", {"page_range": [2, 2]}, "native-page-range")
        assert [p["page_number"] for p in value["pages"]] == [2]
        assert "Native ALPHA page 2" in value["content"] and "Native ALPHA page 1" not in value["content"]
        import pypdfium2 as pdfium
        with pdfium.PdfDocument.new() as mixed_routes:
            for name in ("native.pdf", "scanned.pdf", "table.pdf"):
                with pdfium.PdfDocument(args.fixtures / name) as original:
                    mixed_routes.import_pages(original, [0])
            mixed_routes.new_page(612, 792).close()
            mixed_routes.save(args.fixtures / "mixed-routes.pdf")
        value = extract("mixed-routes.pdf", {"native_fast_path": True})
        assert [p["page_number"] for p in value["pages"]] == [1, 2, 3, 4]
        assert [p["route"] for p in value["pages"]] == ["native_rules", "docling", "docling", "docling"]
        assert value["pages"][0]["dimensions"] == native["pages"][0]["dimensions"]
        assert "BETA" in value["pages"][1]["content"] and value["pages"][1]["image_indices"]
        assert value["pages"][2]["tables"][0]["cells"][1] == ["Apples", "12", "24"]
        assert not value["pages"][3]["content"].strip()
        with pdfium.PdfDocument(args.fixtures / "native.pdf") as original:
            with pdfium.PdfDocument.new() as long_pdf:
                for _ in range(20):
                    long_pdf.import_pages(original)
                long_pdf.save(args.fixtures / "long-native.pdf")
        value = extract("long-native.pdf", {"native_fast_path": True}, "long-chunks")
        assert [p["page_number"] for p in value["pages"]] == list(range(1, 41))
        metrics = value["metadata"]["additional"]["metrics"]
        assert metrics["chunks"] >= 3 and metrics["ocr_calls"] == 0
        assert len(metrics["worker_pids"]) >= min(2, report["info"]["workers"])
        context = {"source_resource_id": str(uuid.uuid4()), "parse_run_id": run}
        response = client.post("/extract-async", json={"inputs": [{"text": "异步完整正文 ALPHA"}], "file_contexts": [context]})
        assert response.status_code == 202
        job = response.json()["job_id"]
        for _ in range(100):
            state = client.get("/jobs/" + job).json()
            if state["result_state"] == "available":
                break
            time.sleep(.05)
        assert client.head(f"/jobs/{job}/result").status_code == 200
        assert client.get("/jobs/" + job).json()["result_state"] == "available"
        assert "异步完整正文" in client.get(f"/jobs/{job}/result").json()["result"]["results"][0]["content"]
        assert client.get(f"/jobs/{job}/result").status_code == 410
        report["real_async_result_consumption"] = True
        manifest = client.get(f"/parse-runs/{run}/resources")
        manifest.raise_for_status()
        report["resource_count"] = len(manifest.json()["uploaded_resources"])
    report["success"] = True
    (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print("Real CPU smoke checks passed", flush=True)


if __name__ == "__main__":
    main()
