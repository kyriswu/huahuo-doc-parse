#!/usr/bin/env python3
"""Small synthetic fixtures with independently checkable native/OCR text."""
from __future__ import annotations

import argparse
from pathlib import Path

from docx import Document
from PIL import Image, ImageDraw, ImageFont
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


def make(root):
    root.mkdir(parents=True, exist_ok=True)
    font = ImageFont.truetype("DejaVuSans.ttf", 42)
    picture = Image.new("RGB", (900, 180), "white")
    draw = ImageDraw.Draw(picture)
    draw.text((30, 35), "IMAGE ONLY OMEGA 2026", font=font, fill="black")
    draw.text((30, 100), "Original embedded bitmap", font=font, fill="black")
    picture.save(root / "picture.png")
    picture.save(root / "two-pages.tiff", save_all=True, append_images=[picture])
    pdf = canvas.Canvas(str(root / "native.pdf"), pagesize=(612, 792))
    for number in (1, 2):
        pdf.setFont("Helvetica", 12)
        for line in range(8):
            pdf.drawString(72, 720 - line * 28, f"Native ALPHA page {number} line {line}. Full text must survive.")
        pdf.showPage()
    pdf.save()
    pdf = canvas.Canvas(str(root / "mixed.pdf"), pagesize=(612, 792))
    pdf.drawString(72, 740, "Native heading DELTA remains available")
    pdf.drawImage(ImageReader(picture), 72, 480, width=450, height=90)
    pdf.save()
    scan = Image.new("RGB", (1000, 1400), "white")
    ImageDraw.Draw(scan).text((80, 160), "SCANNED BETA 2026", font=font, fill="black")
    ImageDraw.Draw(scan).text((80, 250), "CPU OCR must recover this text", font=font, fill="black")
    pdf = canvas.Canvas(str(root / "scanned.pdf"), pagesize=(500, 700))
    pdf.drawImage(ImageReader(scan), 0, 0, width=500, height=700)
    pdf.save()
    pdf = canvas.Canvas(str(root / "table.pdf"), pagesize=(612, 792))
    rows = [["Item", "Quantity", "Cost"], ["Apples", "12", "24"], ["Pears", "10", "30"], ["Total", "22", "54"]]
    for row, values in enumerate(rows):
        for col, value in enumerate(values):
            pdf.drawString(85 + col * 150, 690 - row * 35, value)
    for row in range(5):
        pdf.line(72, 715 - row * 35, 522, 715 - row * 35)
    for col in range(4):
        pdf.line(72 + col * 150, 715, 72 + col * 150, 575)
    pdf.save()
    doc = Document()
    doc.add_heading("Native DOCX ALPHA", level=1)
    doc.add_paragraph("原生中文段落必须保留。中文与 English 2026。")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Product", "Count"
    table.cell(1, 0).text, table.cell(1, 1).text = "Apple", "12"
    doc.add_picture(str(root / "picture.png"))
    doc.save(root / "native.docx")
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = "PPTX ALPHA"
    slide.shapes.add_picture(str(root / "picture.png"), Inches(1), Inches(2), width=Inches(7))
    presentation.save(root / "native.pptx")
    workbook = Workbook()
    workbook.active.append(["Product", "Count"])
    workbook.active.append(["Apple", 12])
    workbook.save(root / "native.xlsx")
    (root / "native.txt").write_text("完整原生文本 ALPHA\n第二段内容。\n")
    (root / "native.html").write_text("<html><body><h1>HTML ALPHA</h1><p>完整原生段落。</p></body></html>")
    (root / "native.csv").write_text("Product,Count\nApple,12\nPear,10\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("verification/fixtures"))
    make(parser.parse_args().output)
