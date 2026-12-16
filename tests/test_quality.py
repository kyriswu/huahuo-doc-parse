import io
from contextlib import closing
from unittest.mock import patch

import pypdfium2 as pdfium
import pytest
from docling_core.types.doc import TableCell, TableData, TableItem
from reportlab.pdfgen import canvas

from service.adapter import native_page, sparse_page_warning
from service.config import Settings
from service.pdf_backend import remove_repeated_watermarks
from service.tables import empty_table_warning, export_table


def watermarked_pdf(text, alpha=.2, angle=45, tiled=True):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(600, 800))
    pdf.setFont("Helvetica", 12)
    pdf.drawString(40, 760, "Actual contract amount: -11.90. Preserve this body text.")
    centers = [(x, y) for x in (100, 300, 500) for y in (120, 320, 520, 720)] if tiled else [(300, 400)]
    for x, y in centers:
        pdf.saveState()
        pdf.translate(x, y)
        pdf.rotate(angle)
        pdf.setFillAlpha(alpha)
        pdf.setFont("Helvetica", 30)
        pdf.drawCentredString(0, 0, text)
        pdf.restoreState()
    pdf.save()
    return output.getvalue()


@pytest.mark.parametrize("label", ["CONFIDENTIAL 2026", "INTERNAL COPY"])
def test_generic_tiled_watermarks_are_removed_without_altering_the_input(label):
    original = watermarked_pdf(label)
    with pdfium.PdfDocument(original) as doc:
        page = doc[0]
        assert remove_repeated_watermarks(page) == 12
        with closing(page.get_textpage()) as text:
            output = text.get_text_range()
            assert label not in output
            assert "Actual contract amount: -11.90" in output
        page.close()
    # Reload the unmodified input bytes: filtering must never rewrite the source.
    with pdfium.PdfDocument(original) as doc:
        page = doc[0]
        with closing(page.get_textpage()) as text:
            assert text.get_text_range().count(label) == 12
        page.close()


@pytest.mark.parametrize("values", [dict(alpha=1), dict(tiled=False), dict(angle=0)])
def test_opaque_labels_single_stamps_and_horizontal_text_are_preserved(values):
    with pdfium.PdfDocument(watermarked_pdf("IMPORTANT LABEL", **values)) as doc:
        page = doc[0]
        assert remove_repeated_watermarks(page) == 0
        with closing(page.get_textpage()) as text:
            assert "IMPORTANT LABEL" in text.get_text_range()
        page.close()


def test_watermark_words_inside_a_body_paragraph_are_not_deleted():
    with pdfium.PdfDocument(watermarked_pdf("Preserve this body text.")) as doc:
        page = doc[0]
        assert remove_repeated_watermarks(page) == 12
        with closing(page.get_textpage()) as text:
            assert "Actual contract amount: -11.90. Preserve this body text." in text.get_text_range()
        page.close()


def test_table_export_preserves_model_predicted_merged_cell_spans():
    cells = [TableCell(text="Merged title", row_span=1, col_span=2, start_row_offset_idx=0,
                      end_row_offset_idx=1, start_col_offset_idx=0, end_col_offset_idx=2),
             TableCell(text="Cost", row_span=1, col_span=1, start_row_offset_idx=1,
                       end_row_offset_idx=2, start_col_offset_idx=0, end_col_offset_idx=1),
             TableCell(text="-11.90", row_span=1, col_span=1, start_row_offset_idx=1,
                       end_row_offset_idx=2, start_col_offset_idx=1, end_col_offset_idx=2)]
    table = TableItem(self_ref="#/tables/0", data=TableData(num_rows=2, num_cols=2, table_cells=cells))
    result = export_table(table, 3, 0)
    assert result["cells"][1] == ["Cost", "-11.90"]
    assert result["num_rows"] == result["num_cols"] == 2
    assert len(result["merged_cells"]) == 1
    assert result["merged_cells"][0]["col_span"] == 2
    assert result["merged_cells"][0]["end_col_offset_idx"] == 2


def test_empty_tables_warn_instead_of_claiming_complete_structure():
    value = {"table_id": "table-33-1", "page_number": 33, "cells": [["", " "]]}
    assert empty_table_warning(value)["code"] == "empty_table"
    value["cells"] = [["Cost", "11.90"]]
    assert empty_table_warning(value) is None


def test_numeric_only_pages_and_asset_tokens_do_not_establish_page_completeness():
    warning = sparse_page_warning({"page_number": 40, "content": "30\n@@DOCLING_ASSET_" + "a" * 32 + "@@"})
    assert warning["code"] == "sparse_page_text" and warning["letter_count"] == 0
    assert sparse_page_warning({"page_number": 1, "content": "A genuine paragraph remains available."}) is None


@pytest.mark.parametrize("kind", ["plain", "blank", "invisible", "rotated_text", "equation"])
def test_native_fast_path_accepts_only_plain_visible_text(kind):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(600, 800))
    if kind == "invisible":
        text = pdf.beginText(50, 740)
        text.setTextRenderMode(3)
        text.textLine("Hidden text can look like a normal paragraph.")
        pdf.drawText(text)
    elif kind == "rotated_text":
        pdf.translate(50, 740)
        pdf.rotate(35)
        pdf.drawString(0, 0, "Visible diagonal text.")
    elif kind == "equation":
        pdf.drawString(50, 740, "a = b + c")
    elif kind == "plain":
        pdf.drawString(50, 740, "First line of the notice.")
        pdf.drawString(50, 720, "Second line of the notice.")
    pdf.showPage()
    pdf.save()
    with pdfium.PdfDocument(output.getvalue()) as document, closing(document[0]) as page:
        text = native_page(page)
    if kind == "plain":
        assert text == "First line of the notice.\n\nSecond line of the notice."
    else:
        assert text is None


def test_32_core_profile_fits_the_existing_worker_budget():
    with patch("service.config.cpu_capacity", return_value=32):
        settings = Settings(workers=4, threads=8)
        assert settings.workers * settings.threads == 32
        with pytest.raises(ValueError, match="exceeds"):
            Settings(workers=4, threads=9)
