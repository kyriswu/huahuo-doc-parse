"""Preserve per-page Markdown and flag formulas without a decoded expression."""
import re
from html import escape

from docling_core.transforms.serializer.common import create_ser_result
from docling_core.transforms.serializer.markdown import MarkdownDocSerializer, MarkdownParams, MarkdownTextSerializer
from docling_core.types.doc import ContentLayer, FormulaItem


def unresolved_formula(item):
    return isinstance(item, FormulaItem) and not item.text.strip()


class FormulaTextSerializer(MarkdownTextSerializer):
    def serialize(self, *, item, **kwargs):
        if not unresolved_formula(item):
            return super().serialize(item=item, **kwargs)
        original = escape(" ".join(item.orig.split()), quote=False)
        original = re.sub(r"([\\`*_\[\]$|~])", r"\\\1", original)
        text = "[Unresolved formula]"
        if original:
            text += " " + original
        return create_ser_result(text=text, span_source=item)


def export_page_markdown(document, page_number):
    # Docling's default export skips children of pictures, including native text.
    return MarkdownDocSerializer(doc=document, text_serializer=FormulaTextSerializer(), params=MarkdownParams(
        pages={page_number} if document.pages else None, layers=set(ContentLayer),
        image_placeholder="", traverse_pictures=True)).serialize().text


def formula_warnings(document, first_page):
    warnings = {}
    for item in document.texts:
        if not unresolved_formula(item):
            continue
        for provenance in item.prov or [None]:
            number = provenance.page_no if provenance else first_page
            warning = {"code": "unresolved_formula", "page_number": number,
                       "message": "Formula could not be decoded. Check the source page."}
            if provenance:
                warning["bbox"] = provenance.bbox.model_dump(mode="json")
            warnings.setdefault(number, []).append(warning)
    return warnings
