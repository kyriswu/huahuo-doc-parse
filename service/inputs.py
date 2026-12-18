"""Validate and spool multipart/JSON inputs without exposing server-side paths."""
from __future__ import annotations

import asyncio
import base64
import binascii
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Annotated

import orjson
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.datastructures import UploadFile

from .adapter import MIMES
from .callbacks import destination
from .config import ParseOptions
from .errors import FileFailure
from .presentation import count_slides

pdf_lock = threading.Lock()


class FileContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_resource_id: uuid.UUID
    parse_run_id: uuid.UUID


class JsonInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str | None = None
    data_base64: str | None = None
    mime_type: str = "text/plain"
    filename: str | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.text is None) == (self.data_base64 is None):
            raise ValueError("Each input requires exactly one of text or data_base64")
        if self.text is not None and self.mime_type not in {"text/plain", "text/markdown", "text/html", "text/csv"}:
            raise ValueError("text inputs require a supported text MIME type")
        return self


class JsonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inputs: Annotated[list[JsonInput], Field(min_length=1)]
    file_contexts: list[FileContext]
    config: dict = Field(default_factory=dict)
    callback_url: str | None = None


def inspect_document(path, suffix, settings):
    if suffix == ".pdf":
        import pypdfium2 as pdfium
        with pdf_lock, pdfium.PdfDocument(path) as document:
            count = len(document)
    elif suffix in {".docx", ".xlsx", ".pptx"}:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > 100000 or sum(info.file_size for info in infos) > settings.max_request_bytes * 4:
                raise ValueError("Office archive exceeds the expanded-size limit")
            count = count_slides(archive) if suffix == ".pptx" else 1
    elif suffix in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp"}:
        from PIL import Image
        with Image.open(path) as image:
            count = getattr(image, "n_frames", 1)
            image.verify()
    else:
        count = 1
    if not 1 <= count <= settings.max_pages:
        raise ValueError("Input page count is empty or exceeds DOCLING_MAX_PAGES")
    return count


def validate_office_metadata(path):
    """Verify the mandatory OPC metadata without decompressing untrusted parts."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = {name.casefold() for name in archive.namelist()}
            if not {"[content_types].xml", "_rels/.rels"}.issubset(names):
                raise FileFailure("INPUT_INVALID")
    except zipfile.BadZipFile:
        raise FileFailure("INPUT_INVALID") from None


def suffix_for(name, mime):
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(name).suffix.lower()
    if not suffix:
        suffix = next((ext for ext, value in MIMES.items() if value == mime), "")
    if suffix not in MIMES:
        raise ValueError("Unsupported input format")
    return name or ("input" + suffix), suffix


async def parse_request(request, settings, directory, asynchronous):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    files, contexts = [], []
    callback_url = None
    form = None
    try:
        if content_type == "application/json":
            values = JsonRequest.model_validate(orjson.loads(await request.body()))
            if len(values.inputs) > settings.max_files:
                raise ValueError("Too many inputs")
            contexts = values.file_contexts
            config = values.config
            callback_url = values.callback_url
            for index, value in enumerate(values.inputs):
                name, suffix = suffix_for(value.filename, value.mime_type)
                try:
                    data = value.text.encode("utf-8") if value.text is not None else base64.b64decode(value.data_base64, validate=True)
                except (ValueError, binascii.Error):
                    raise ValueError("Invalid base64 input") from None
                if not data or len(data) > settings.max_file_bytes:
                    raise ValueError("Input is empty or exceeds DOCLING_MAX_FILE_BYTES")
                path = directory / (str(index) + suffix)
                await asyncio.to_thread(path.write_bytes, data)
                files.append({"name": name, "path": str(path), "suffix": suffix})
        elif content_type == "multipart/form-data":
            form = await request.form(max_files=settings.max_files, max_fields=4,
                                      max_part_size=settings.max_file_bytes)
            values = {}
            for key, value in form.multi_items():
                if key not in {"files", "file_contexts", "config", "callback_url"}:
                    raise ValueError(f"Unsupported multipart field: {key}")
                if key == "files":
                    if not isinstance(value, UploadFile):
                        raise ValueError("files fields must be uploaded files")
                    index = len(files)
                    name, suffix = suffix_for(value.filename, value.content_type)
                    path = directory / (str(index) + suffix)
                    size = 0
                    with path.open("wb") as stream:
                        while data := await value.read(1024 * 1024):
                            size += len(data)
                            if size > settings.max_file_bytes:
                                raise HTTPException(413, "Uploaded input exceeds DOCLING_MAX_FILE_BYTES")
                            await asyncio.to_thread(stream.write, data)
                    if not size:
                        raise ValueError("Empty input file")
                    files.append({"name": name, "path": str(path), "suffix": suffix})
                else:
                    if key in values or not isinstance(value, str):
                        raise ValueError("Duplicate or invalid multipart metadata field")
                    values[key] = value
            contexts = [FileContext.model_validate(context) for context in orjson.loads(values.get("file_contexts", "[]"))]
            config = orjson.loads(values.get("config", "{}"))
            callback_url = values.get("callback_url")
        else:
            raise HTTPException(415, "Use application/json or multipart/form-data")
        if not files or len(files) > settings.max_files or len(contexts) != len(files):
            raise ValueError("file_contexts must contain one ordered UUID context for each input")
        if callback_url is not None and not asynchronous:
            raise ValueError("callback_url is only supported by /extract-async")
        # Validate JSON in JSON mode to accept the documented page_range array,
        # while retaining strict booleans and rejection of unknown CUDA knobs.
        options = ParseOptions.model_validate_json(orjson.dumps({"table_mode": settings.table_mode, **config}))
        target = await destination(callback_url, settings) if callback_url is not None else None
        for source in files:
            try:
                source["page_count"] = await asyncio.to_thread(
                    inspect_document, Path(source["path"]), source["suffix"], settings)
            except Exception:
                raise ValueError("Input document cannot be opened or exceeds a format limit") from None
        return files, [context.model_dump(mode="json") for context in contexts], options, target
    except HTTPException:
        raise
    except (ValidationError, ValueError, TypeError, OSError, zipfile.BadZipFile) as error:
        # Do not echo raw validation inputs, uploaded content, callback URLs or
        # library exceptions containing server paths into API errors.
        detail = str(error) if type(error) is ValueError else "Invalid input, file_contexts or CPU configuration"
        raise HTTPException(400, detail) from None
    finally:
        if form is not None:
            await form.close()
