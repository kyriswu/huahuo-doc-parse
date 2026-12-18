"""Persistent CPU Docling adapter. Imports ML libraries only inside parse workers."""
from __future__ import annotations

import hashlib
import io
import platform
import re
import resource
import threading
import time
import unicodedata
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path


from .config import ParseOptions, Settings
from .errors import FileFailure

MIMES = {".pdf": "application/pdf", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".html": "text/html",
         ".htm": "text/html", ".md": "text/markdown", ".txt": "text/plain", ".csv": "text/csv",
         ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".tif": "image/tiff",
         ".tiff": "image/tiff", ".webp": "image/webp", ".bmp": "image/bmp"}


class InferenceStage:
    """Share one compute budget across OCR/layout/table threads within a worker."""
    def __init__(self, inner, gate):
        object.__setattr__(self, "inner", inner)
        object.__setattr__(self, "gate", gate)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def __setattr__(self, name, value):
        setattr(self.inner, name, value)

    def __call__(self, *args, **kwargs):
        # Models yield generators; keep the lock through their actual iteration.
        with self.gate:
            yield from self.inner(*args, **kwargs)


def encode_image(image, options):
    from PIL import Image
    if image.mode in ("RGBA", "LA") or "transparency" in image.info:
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        image = background
    else:
        image = image.convert("RGB")
    image.thumbnail((options.max_image_dimension, options.max_image_dimension))
    stream = io.BytesIO()
    image.save(stream, format="JPEG", quality=options.jpeg_quality)
    return stream.getvalue(), image.size


def image_asset(image, directory, options, page_number, index, bbox=None, ocr=None):
    data, (width, height) = encode_image(image, options)
    digest = hashlib.sha256(data).hexdigest()
    path = directory / (digest + ".jpg")
    path.write_bytes(data)
    token = "@@DOCLING_ASSET_" + uuid.uuid4().hex + "@@"
    return {"path": str(path), "token": token, "sha256": digest, "bytes": len(data), "width": width,
            "height": height, "format": "jpeg", "mime_type": "image/jpeg", "page_number": page_number,
            "image_index": index, "bbox": bbox, "ocr_text": (ocr or {}).get("text", ""),
            "ocr_status": (ocr or {}).get("status", "unavailable")}


def sparse_page_warning(page):
    text = re.sub(r"@@DOCLING_ASSET_[0-9a-f]+@@", "", page["content"])
    letters = sum(c.isalpha() for c in text)
    if letters < 8:
        return {"code": "sparse_page_text", "page_number": page["page_number"], "letter_count": letters,
                "message": "Very little non-numeric text was extracted; page completeness is not established."}
    return None


def native_page(page, record_rejection=None):
    """Conservative opt-in: plain single-column paragraphs only. No semantic guarantee."""
    import pypdfium2.raw as raw
    def reject(reason):
        if record_rejection is not None:
            record_rejection(reason)

    if page.get_rotation():
        return reject("rotation")
    if raw.FPDFPage_GetAnnotCount(page) != 0:
        return reject("annotation")
    for obj in page.get_objects():
        if obj.type != raw.FPDF_PAGEOBJ_TEXT:
            return reject({raw.FPDF_PAGEOBJ_IMAGE: "image", raw.FPDF_PAGEOBJ_PATH: "drawing",
                           raw.FPDF_PAGEOBJ_FORM: "form"}.get(obj.type, "other_object"))
        if raw.FPDFPageObj_HasTransparency(obj) or raw.FPDFTextObj_GetTextRenderMode(obj) != raw.FPDF_TEXTRENDERMODE_FILL:
            return reject("text_rendering")
        matrix = obj.get_matrix()
        if matrix.a <= 0 or matrix.d <= 0 or abs(matrix.b) > 1e-6 or abs(matrix.c) > 1e-6:
            return reject("transformed_text")
    textpage = page.get_textpage()
    try:
        count = textpage.count_rects()
        if not count:
            return reject("empty_text")
        rects = [textpage.get_rect(i) for i in range(count)]
        # Tables/columns often have two disjoint text boxes on the same baseline.
        rows = sorted(rects, key=lambda b: (-b[3], b[0]))
        for first, second in zip(rows, rows[1:], strict=False):
            if abs(first[3] - second[3]) < min(first[3] - first[1], second[3] - second[1]) * .5:
                return reject("shared_baseline")
        # Deliberately limit this path to uniform-font paragraphs with common left alignment.
        heights = [b[3] - b[1] for b in rows if b[3] > b[1]]
        if not heights or max(heights) > min(heights) * 1.25:
            return reject("mixed_line_heights")
        if max(b[0] for b in rows) - min(b[0] for b in rows) > page.get_width() * .08:
            return reject("alignment")
        text = "\n\n".join(textpage.get_text_bounded(*b).strip() for b in rows).strip()
        if not any(char.isalpha() for char in text):
            return reject("no_letters")
        for char in text:
            if char.isspace():
                continue
            if char in "\ufffd\u25a1$²³¹" or unicodedata.category(char) in {"Sm", "Cc", "Co"}:
                return reject("special_glyph")
        return text
    finally:
        textpage.close()


class Adapter:
    def __init__(self, settings: Settings):
        import torch
        import cv2
        from rapidocr import OCRVersion
        from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.layout_model_specs import DOCLING_LAYOUT_HERON
        from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions, TableFormerMode
        from docling.datamodel.settings import settings as docling_settings
        from docling.document_converter import DocumentConverter, ImageFormatOption, PdfFormatOption
        from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline
        from .ocr import RegionOcrModel
        from .pdf_backend import WatermarkPdfDocumentBackend

        torch.set_num_threads(settings.threads)
        torch.set_num_interop_threads(1)
        cv2.setNumThreads(1)
        docling_settings.debug.profile_pipeline_timings = True
        policy = settings

        class PdfBackend(WatermarkPdfDocumentBackend):
            filter_watermarks = policy.filter_pdf_watermarks

        class RegionPipeline(StandardPdfPipeline):
            def _make_ocr_model(self, art_path):
                return RegionOcrModel(enabled=self.pipeline_options.do_ocr, artifacts_path=art_path,
                                      options=self.pipeline_options.ocr_options,
                                      accelerator_options=self.pipeline_options.accelerator_options, policy=policy)

        options = PdfPipelineOptions(
            artifacts_path=settings.model_dir.resolve(),
            accelerator_options=AcceleratorOptions(device=AcceleratorDevice.CPU, num_threads=settings.threads),
            do_ocr=True, do_table_structure=settings.table_mode != "off",
            do_formula_enrichment=False, do_code_enrichment=False,
            do_picture_classification=False, do_picture_description=False,
            generate_page_images=False, generate_picture_images=False, generate_table_images=False,
            generate_parsed_pages=True, layout_batch_size=settings.layout_batch_size,
            ocr_batch_size=settings.layout_batch_size, table_batch_size=2,
            queue_max_size=settings.layout_batch_size * 2,
            enable_remote_services=False, allow_external_plugins=False,
            ocr_options=RapidOcrOptions(backend="onnxruntime", force_full_page_ocr=False,
                rapidocr_params={"EngineConfig.onnxruntime.inter_op_num_threads": 1,
                                 "EngineConfig.onnxruntime.intra_op_num_threads": settings.threads,
                                 "Global.log_level": "warning", "Det.ocr_version": OCRVersion.PPOCRV4,
                                 "Rec.ocr_version": OCRVersion.PPOCRV4, "Cls.ocr_version": OCRVersion.PPOCRV4}),
        )
        options.layout_options.model_spec = DOCLING_LAYOUT_HERON.model_copy(
            update={"revision": "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"})
        options.table_structure_options.mode = TableFormerMode.ACCURATE if settings.table_mode == "accurate" else TableFormerMode.FAST
        self.converter = DocumentConverter(allowed_formats=[InputFormat.PDF, InputFormat.IMAGE, InputFormat.DOCX,
            InputFormat.PPTX, InputFormat.XLSX, InputFormat.HTML, InputFormat.MD, InputFormat.CSV],
            format_options={InputFormat.PDF: PdfFormatOption(backend=PdfBackend,
                            pipeline_cls=RegionPipeline, pipeline_options=options),
                            InputFormat.IMAGE: ImageFormatOption(pipeline_cls=RegionPipeline, pipeline_options=options)})
        self.converter.initialize_pipeline(InputFormat.PDF)
        self.pipeline = self.converter._get_pipeline(InputFormat.PDF)
        self.inference_gate = threading.Lock()
        self.pipeline.ocr_model = InferenceStage(self.pipeline.ocr_model, self.inference_gate)
        self.pipeline.layout_model = InferenceStage(self.pipeline.layout_model, self.inference_gate)
        self.pipeline.table_model = InferenceStage(self.pipeline.table_model, self.inference_gate)
        self.settings = settings
        self.table_models = {settings.table_mode: self.pipeline.table_model} if settings.table_mode != "off" else {}
        self.quantized = []
        if settings.precision == "int8":
            self._quantize(self.pipeline.layout_model.layout_predictor, "layout")
            if settings.table_mode != "off":
                self._quantize(self.pipeline.table_model.tf_predictor, "table_" + settings.table_mode)

    def _quantize(self, predictor, name):
        import torch
        engine = "qnnpack" if platform.machine() == "aarch64" else "x86"
        if engine not in torch.backends.quantized.supported_engines:
            raise RuntimeError(f"Dynamic INT8 engine {engine} is unavailable")
        torch.backends.quantized.engine = engine
        # RT-DETR examines Linear.weight as a tensor; replacing it with a method
        # breaks that access. Limit conversion to independently safe feed-forward
        # linear layers rather than claiming full-model INT8 execution.
        count = 0
        for child_name, child in list(predictor._model.named_modules()):
            if not child_name or not isinstance(child, torch.nn.Linear):
                continue
            if any(token in child_name for token in ("sampling_offsets", "attention_weights", "output_proj", "out_proj", "value_proj", "bbox", "score", "class", "enc_output", "dec_score", "input_proj")):
                continue
            parent_name, _, leaf = child_name.rpartition(".")
            parent = predictor._model.get_submodule(parent_name) if parent_name else predictor._model
            converted = torch.ao.quantization.quantize_dynamic(torch.nn.Sequential(child), {torch.nn.Linear}, dtype=torch.qint8)[0]
            if not isinstance(converted, torch.ao.nn.quantized.dynamic.Linear):
                continue
            setattr(parent, leaf, converted)
            count += 1
        if not count:
            raise RuntimeError(f"No compatible dynamic INT8 Linear layers found in {name}")
        self.quantized.append({"model": name, "linear_layers": count, "engine": engine, "scope": "dynamic_linear_only"})

    def configure(self, options):
        from docling.datamodel.pipeline_options import TableStructureOptions, TableFormerMode
        from docling.models.stages.table_structure.table_structure_model import TableStructureModel
        self.pipeline.ocr_model.enabled = options.ocr_enabled
        mode = options.table_mode
        if mode != "off" and mode not in self.table_models:
            model = TableStructureModel(enabled=True, artifacts_path=self.settings.model_dir.resolve(),
                options=TableStructureOptions(mode=TableFormerMode.ACCURATE if mode == "accurate" else TableFormerMode.FAST),
                accelerator_options=self.pipeline.pipeline_options.accelerator_options)
            if self.settings.precision == "int8":
                self._quantize(model.tf_predictor, "table_" + mode)
            # Keep one table model resident; switches unload the previous mode.
            self.table_models = {mode: InferenceStage(model, self.inference_gate)}
        if mode != "off":
            self.pipeline.table_model = self.table_models[mode]
        self.pipeline.table_model.enabled = mode != "off"
        self.pipeline.ocr_model.reset()
        self.picture_regions = 0

    def warm(self, directory):
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new("RGB", (640, 160), "white")
        font = ImageFont.truetype("DejaVuSans.ttf", 36)
        ImageDraw.Draw(image).text((24, 50), "ALPHA 2026 CPU", fill="black", font=font)
        path = directory / "warmup.png"
        image.save(path)
        parsed = self.parse({"path": str(path), "directory": str(directory / "warm"), "start": 1, "end": 1,
                             "options": ParseOptions(export_images=False, table_mode=self.settings.table_mode).model_dump()})
        if "ALPHA" not in parsed["pages"][0]["content"] or not parsed["metrics"]["ocr_calls"]:
            raise RuntimeError("CPU warm-up OCR did not recognize the expected text")

    def parse(self, task):
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw
        from .ocr import intersect

        began = time.perf_counter()
        path, directory = Path(task["path"]), Path(task["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        options = ParseOptions.model_validate(task["options"])
        suffix = path.suffix.lower()
        if suffix in (".txt", ".md"):
            try:
                text = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                raise FileFailure("INPUT_INVALID") from None
            text = re.sub(r"<(/?KB(?:IMAGE|FORMULA)\b)", r"&lt;\1", text, flags=re.I)
            return {"pages": [{"page_number": 1, "content": text, "tables": [], "assets": []}],
                    "metrics": {"ocr_calls": 0, "ocr_regions": 0, "layout_pages": 0,
                                "native_fast_pages": 1, "seconds": time.perf_counter() - began}}
        fast_pages, pdf = {}, None
        rejections = {}
        start, end = task["start"], task["end"]
        if suffix == ".pdf":
            pdf = pdfium.PdfDocument(path)
        try:
            if pdf and options.native_fast_path:
                for number in range(start, end + 1):
                    try:
                        with closing(pdf[number - 1]) as page:
                            text = native_page(page, lambda reason, page_number=number: rejections.update({page_number: reason}))
                            if text is not None:
                                width, height = page.get_size()
                                fast_pages[number] = (text, {"width": width, "height": height})
                    except pdfium.PdfiumError:
                        # Let the regular backend handle or report the PDF error.
                        rejections[number] = "inspection_failed"
            pending = [n for n in range(start, end + 1) if n not in fast_pages]
            runs = []
            for number in pending:
                if runs and runs[-1][1] + 1 == number:
                    runs[-1][1] = number
                else:
                    runs.append([number, number])
            if not pdf:
                runs = [[start, end]]
            if runs:
                self.configure(options)
            from .markdown import export_page_markdown, formula_warnings

            converted, timings = [], {}
            for first, last in runs:
                kwargs = {"page_range": (first, last)} if pdf else {}
                result = self.converter.convert(path, raises_on_error=False, **kwargs)
                if result.status.value != "success":
                    raise RuntimeError("Docling conversion did not complete successfully: " + result.status.value)
                converted.append(result)
                for name, value in result.timings.items():
                    timings[name] = timings.get(name, 0) + value.total()
            pages = {}
            for number, (text, dimensions) in fast_pages.items():
                pages[number] = {"page_number": number, "content": text, "tables": [], "assets": [],
                                 "route": "native_rules", "dimensions": dimensions}
            restored_formulas = 0
            for result in converted:
                document = result.document
                filtered_watermarks = getattr(result.input._backend, "filtered_watermarks", {})
                restored = {}
                if pdf:
                    from .pdf_scripts import restored_pdf_scripts
                    restored = restored_pdf_scripts(document, pdf)
                    restored_formulas += sum(bool(markdown) for markdown in restored.values())
                repairs = []
                if pdf and options.table_mode == "fast":
                    from .tables import align_rectangular_columns
                    for table in document.tables:
                        count = align_rectangular_columns(table)
                        if count:
                            repairs.append({"code": "fast_table_column_alignment", "cells": count,
                                            "page_number": table.prov[0].page_no if table.prov else 1})
                # The extraction protocol treats a workbook as one logical page,
                # while Docling assigns each worksheet its own page provenance.
                workbook = suffix == ".xlsx"
                page_numbers = list(document.pages) if pdf or suffix in (".pptx", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp") else [1]
                if not page_numbers:
                    page_numbers = [1]
                unresolved = formula_warnings(document, page_numbers[0])
                if workbook:
                    unresolved = {1: [dict(warning, page_number=1) for warnings in unresolved.values() for warning in warnings]}
                for number in page_numbers:
                    content = export_page_markdown(document, None if workbook else number, restored)
                    p = None if workbook else document.pages.get(number)
                    pages[number] = {"page_number": number, "content": content, "tables": [], "assets": [],
                                     "route": "docling", "dimensions": p.size.model_dump() if p else None,
                                     "processing_warnings": [r for r in repairs if r["page_number"] == number]
                                     + unresolved.get(number, [])}
                    if number in rejections:
                        pages[number]["native_rejection_reason"] = rejections[number]
                    if filtered_watermarks.get(number):
                        pages[number]["processing_warnings"].append({"code": "repeated_watermark_filtered",
                            "page_number": number, "objects": filtered_watermarks[number]})
                for index, table in enumerate(document.tables):
                    from .tables import empty_table_warning, export_table
                    number = table.prov[0].page_no if table.prov and not workbook else page_numbers[0]
                    output = export_table(table, number, index)
                    pages[number]["tables"].append(output)
                    warning = empty_table_warning(output)
                    if warning:
                        pages[number].setdefault("processing_warnings", []).append(warning)
                if not pdf:
                    for index, picture in enumerate(document.pictures):
                        # The PDF path never exports Docling picture crops. Simple
                        # Office backends supply real embedded pictures here.
                        image = picture.get_image(document)
                        if image is None:
                            continue
                        number = picture.prov[0].page_no if picture.prov and not workbook else page_numbers[0]
                        ocr = {"text": "", "status": "disabled"}
                        if options.ocr_enabled and suffix in (".docx", ".pptx", ".xlsx", ".html", ".htm"):
                            ocr = self.ocr_picture(image)
                        if options.export_images:
                            asset = image_asset(image, directory, options, number, index, ocr=ocr)
                            pages[number]["assets"].append(asset)
                            pages[number]["content"] += "\n\n" + asset["token"]
                        if ocr["text"]:
                            pages[number]["content"] += "\n\n" + ocr["text"]
            if suffix in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp") and options.export_images:
                from PIL import Image, ImageSequence
                with Image.open(path) as original:
                    for number, frame in enumerate(ImageSequence.Iterator(original), 1):
                        if number not in pages:
                            raise RuntimeError("The image backend did not return all original image frames")
                        detail = self.pipeline.ocr_model.details.get(number, {})
                        text = "\n".join(cell["text"] for cell in detail.get("cells", []))
                        asset = image_asset(frame.copy(), directory, options, number, 0,
                            ocr={"text": text, "status": "ok" if text else "empty" if options.ocr_enabled else "disabled"})
                        pages[number]["assets"].append(asset)
                        pages[number]["content"] += "\n\n" + asset["token"]
            details = self.pipeline.ocr_model.details if runs else {}
            for number, page_output in pages.items():
                detail = details.get(number, {"regions": [], "skipped": [], "cells": []})
                page_output["ocr"] = detail
                compact = "".join(page_output["content"].split()).replace("\\", "")
                missing = [c["text"] for c in detail["cells"] if "".join(c["text"].split()) not in compact]
                if missing:
                    page_output["content"] += "\n\n" + "\n".join(missing)
            if pdf:
                for number in range(start, end + 1):
                    page_output = pages[number]
                    detail = details.get(number, {"regions": [], "skipped": [], "cells": []})
                    if not options.export_images:
                        continue
                    with closing(pdf[number - 1]) as page:
                        width, height = page.get_size()
                        for index, obj in enumerate(page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])):
                            left, bottom, right, top = obj.get_bounds()
                            rotation = page.get_rotation()
                            if rotation == 90:
                                left, bottom, right, top = bottom, height - right, top, height - left
                            elif rotation == 180:
                                left, bottom, right, top = width - right, height - top, width - left, height - bottom
                            elif rotation == 270:
                                left, bottom, right, top = width - top, left, width - bottom, right
                            box = [left, height - top, right, height - bottom]
                            texts = [c["text"] for c in detail["cells"] if intersect(box, c["bbox"]) >=
                                     .5 * max(1, (c["bbox"][2] - c["bbox"][0]) * (c["bbox"][3] - c["bbox"][1]))]
                            attempted = any(intersect(box, r) > 0 for r in detail["regions"])
                            status = "ok" if texts else "empty" if attempted else "skipped" if options.ocr_enabled else "disabled"
                            bitmap = obj.get_bitmap(render=False)
                            try:
                                image = bitmap.to_pil().copy()
                            finally:
                                # The independent PIL copy owns its pixels. No
                                # view of the PDFium buffer survives this close.
                                bitmap.warn_on_close = False
                                bitmap.close()
                            asset = image_asset(image, directory, options, number, index,
                                                bbox=dict(zip(("x0", "y0", "x1", "y1"), box, strict=True)),
                                                ocr={"text": "\n".join(texts), "status": status})
                            page_output["assets"].append(asset)
                            page_output["content"] += "\n\n" + asset["token"]
            for page in pages.values():
                page["content"] = re.sub(r"<(/?KB(?:IMAGE|FORMULA)\b)", r"&lt;\1", page["content"], flags=re.I)
                if pdf and (warning := sparse_page_warning(page)):
                    page.setdefault("processing_warnings", []).append(warning)
            return {"pages": [pages[n] for n in sorted(pages)], "metrics": {
                "ocr_calls": self.pipeline.ocr_model.calls if runs else 0,
                "ocr_regions": sum(len(d["regions"]) for d in details.values()) + (self.picture_regions if runs else 0),
                "layout_pages": len(pages) - len(fast_pages) if pdf or suffix in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp") else 0,
                "native_fast_pages": len(fast_pages), "native_rejections": dict(Counter(rejections.values())),
                "restored_pdf_formulas": restored_formulas,
                "seconds": time.perf_counter() - began,
                "pipeline_seconds": timings, "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                "precision": self.settings.precision, "quantized": self.quantized}}
        finally:
            if pdf:
                pdf.close()

    def ocr_picture(self, image):
        import numpy as np
        if image.width < self.settings.ocr_min_image_side or image.height < self.settings.ocr_min_image_side or image.width * image.height < self.settings.ocr_min_image_area:
            return {"text": "", "status": "skipped"}
        self.picture_regions += 1
        result = self.pipeline.ocr_model.reader(np.array(image.convert("RGB")))
        texts = list(result.txts) if result is not None and result.txts is not None else []
        return {"text": "\n".join(texts), "status": "ok" if texts else "empty"}
