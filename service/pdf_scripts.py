"""Recover detached native digits on unambiguous equation lines."""
import re
from collections import defaultdict
from contextlib import closing
from ctypes import c_double
from dataclasses import dataclass

import pypdfium2 as pdfium
import pypdfium2.raw as raw
from docling_core.types.doc import DocItemLabel


@dataclass(frozen=True)
class Glyph:
    text: str
    left: float
    right: float
    center_y: float
    baseline: float
    size: float


def _small_digits(value):
    return re.fullmatch(r"[0-9]{1,4}", value) is not None


def _equation(value):
    return (re.fullmatch(r"[A-Za-z0-9 ().+*/-]+=[A-Za-z0-9 ().+*/-]+", value) is not None
            and re.search(r"[A-Za-z]", value) and not re.search(r"[A-Za-z]{2}", value))


def _native_glyphs(page):
    x, baseline = c_double(), c_double()
    with closing(page.get_textpage()) as text:
        for index in range(text.count_chars()):
            code = raw.FPDFText_GetUnicode(text, index)
            if not 32 < code <= 126:
                continue
            if (raw.FPDFText_GetCharAngle(text, index) != 0
                    or not raw.FPDFText_GetCharOrigin(text, index, x, baseline)):
                continue
            left, bottom, right, top = text.get_charbox(index)
            if right > left:
                yield Glyph(chr(code), left, right, (bottom + top) / 2, baseline.value,
                            raw.FPDFText_GetFontSize(text, index))


def _inside(glyphs, box):
    return [g for g in glyphs
            if box.l - 1 <= (g.left + g.right) / 2 <= box.r + 1 and box.b - 1 <= g.center_y <= box.t + 1]


def _restore_line(item, detached, glyphs, height):
    box = item.prov[0].bbox.to_bottom_left_origin(height)
    line = _inside(glyphs, box)
    if not line:
        return {}
    anchor = max(line, key=lambda glyph: glyph.size)
    size = anchor.size
    if size <= 0:
        return {}
    line = sorted((g for g in line if abs(g.baseline - anchor.baseline) < .12 * size and g.size >= .9 * size),
                  key=lambda glyph: glyph.left)
    if "".join(g.text for g in line) != "".join(item.text.split()):
        return {}

    scripts = {}
    claimed = set()
    for digit in detached:
        digit_box = digit.prov[0].bbox.to_bottom_left_origin(height)
        if abs(digit_box.b - anchor.baseline) > size * 1.4 or digit_box.r < box.l or digit_box.l > box.r + size * .35:
            continue
        marks = sorted(_inside(glyphs, digit_box), key=lambda glyph: glyph.left)
        if "".join(g.text for g in marks) != digit.text.strip():
            continue
        shift = marks[0].baseline - anchor.baseline
        if not (.25 * size <= abs(shift) <= .9 * size and all(
                .38 * size <= g.size <= .75 * size and abs(g.baseline - marks[0].baseline) < .1 * size
                for g in marks)):
            continue
        positions = [
            index for index, base in enumerate(line) if base.text.isalnum()
            and -.18 * size <= marks[0].left - base.right <= .35 * size
            and (index + 1 == len(line) or marks[-1].right <= line[index + 1].left + .15 * size)
        ]
        if len(positions) != 1:
            continue
        key = (positions[0], "^" if shift > 0 else "_")
        if key in scripts:
            return {}
        scripts[key] = digit.text.strip()
        claimed.add(digit.self_ref)

    if not scripts:
        return {}
    equation = []
    for index, glyph in enumerate(line):
        equation.append(glyph.text)
        for operator in ("_", "^"):
            if (index, operator) in scripts:
                equation.append(operator + "{" + scripts[index, operator] + "}")
    return {item.self_ref: "$$" + "".join(equation) + "$$", **dict.fromkeys(claimed, "")}


def restored_pdf_scripts(document, pdf):
    equations, numbers = defaultdict(list), defaultdict(list)
    for item in document.texts:
        if item.label != DocItemLabel.TEXT or len(item.prov) != 1 or item.parent is None:
            continue
        key = item.prov[0].page_no, item.parent.cref
        text = item.text.strip()
        if _small_digits(text):
            numbers[key].append(item)
        elif _equation(text):
            equations[key].append(item)

    proposed = []
    for (number, group), candidates in equations.items():
        digits = numbers.get((number, group))
        if not digits:
            continue
        try:
            with closing(pdf[number - 1]) as page:
                if page.get_rotation():
                    continue
                glyphs = list(_native_glyphs(page))
                proposed.extend(_restore_line(item, digits, glyphs, page.get_height()) for item in candidates)
        except pdfium.PdfiumError:
            continue
    # A detached block must have exactly one owner.
    owners = defaultdict(int)
    for result in proposed:
        for key in result:
            owners[key] += 1
    return {key: markdown for result in proposed if all(owners[key] == 1 for key in result)
            for key, markdown in result.items()}
