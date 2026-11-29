"""Visible desktop text and model-space rectangles from the same captured frame."""

from __future__ import annotations

import csv
import hashlib
import io
import math
import subprocess
from dataclasses import dataclass
from typing import NamedTuple

from PIL import Image

_READ_HEIGHT = 36


class WindowIdentity(NamedTuple):
    handle: str
    title: str
    rect: tuple[int, int, int, int]  # native screen-space edges
    pixels: bytes  # digest of the visible, composited crop


@dataclass(frozen=True)
class WindowView:
    title: str
    rect: tuple[int, int, int, int]  # model-space edges, right and bottom exclusive
    image: Image.Image
    identity: WindowIdentity
    keyboard_focus: str | None = None


def window_view(frames, display):
    if len(frames) != 1:
        return None
    window, png = frames[0]
    left, top, right, bottom = window.rect
    x = max(0, left - display.origin_x)
    y = max(0, top - display.origin_y)
    end_x = min(display.screen_width, right - display.origin_x)
    end_y = min(display.screen_height, bottom - display.origin_y)
    if end_x <= x or end_y <= y:
        return None
    with Image.open(io.BytesIO(png)) as desktop:
        if desktop.size != (display.screen_width, display.screen_height):
            return None
        # These are composited screen pixels, including anything covering the window.
        image = desktop.crop((x, y, end_x, end_y)).convert("RGB")
    rect = (
        math.floor(x / display.scale_x),
        math.floor(y / display.scale_y),
        min(display.model_width, math.ceil(end_x / display.scale_x)),
        min(display.model_height, math.ceil(end_y / display.scale_y)),
    )
    identity = WindowIdentity(
        window.handle,
        window.title,
        window.rect,
        hashlib.sha256(image.tobytes()).digest(),
    )
    return WindowView(window.title, rect, image, identity, window.keyboard_focus)


def _words(pixels, mode):
    output = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", str(mode), "tsv"],
        input=pixels,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=True,
    ).stdout.decode()
    return [
        row
        for row in csv.DictReader(io.StringIO(output), delimiter="\t")
        if row.get("level") == "5" and row.get("text", "").strip()
    ]


def _isolated_reads(crops, mode):
    # One page per word keeps its surroundings out of recognition. One process
    # reads the whole batch when several labels need checking.
    data = io.BytesIO()
    crops[0].save(data, "TIFF", save_all=True, append_images=crops[1:])
    pages = [[] for _ in crops]
    for row in _words(data.getvalue(), mode):
        if not row.get("page_num", "").isdecimal():
            continue
        page = int(row["page_num"]) - 1
        if 0 <= page < len(pages):
            pages[page].append(row)
    return [
        page[0]["text"].strip()
        if len(page) == 1 and float(page[0]["conf"]) >= 60
        else None
        for page in pages
    ]


def _word(row, size):
    if float(row["conf"]) < 60:
        return None
    x, y, w, h = (int(row[k]) for k in ("left", "top", "width", "height"))
    if not (0 <= x < x + w <= size[0] and 0 <= y < y + h <= size[1]):
        return None
    return x, y, x + w, y + h, row["text"].strip()


def _overlap(a, b):
    # Fraction of the larger word covered. A fragment is not the whole label.
    x, y, end_x, end_y = a[:4]
    u, v, end_u, end_v = b[:4]
    area = max(0, min(end_x, end_u) - max(x, u)) * max(0, min(end_y, end_v) - max(y, v))
    return (
        area / max((end_x - x) * (end_y - y), (end_u - u) * (end_v - v)) if area else 0
    )


def _corroborate_foreground(png, lines):
    # Sparse layout can find an isolated value that block layout missed or
    # merged. Read its own pixels as a single word before changing any label.
    with Image.open(io.BytesIO(png)) as native:
        scale = min(2, 1280 / max(native.size))
        width, height = (max(1, round(n * scale)) for n in native.size)
        image = native.resize((width, height), Image.Resampling.LANCZOS)
        sx, sy = native.width / width, native.height / height
    data = io.BytesIO()
    image.save(data, "PNG")
    existing = [
        (line, index, w) for line in lines.values() for index, w in enumerate(line)
    ]
    crops, proposals, unplaced = [], [], []
    for row in _words(data.getvalue(), 11):
        sparse = _word(row, image.size)
        if sparse is None:
            continue
        x, y, right, bottom, text = sparse
        word = (
            math.floor(x * sx),
            math.floor(y * sy),
            math.ceil(right * sx),
            math.ceil(bottom * sy),
            text,
        )
        overlaps = [
            (line, idx, old, ratio)
            for line, idx, old in existing
            if (ratio := _overlap(word, old)) > 0
        ]
        if overlaps and (
            len(overlaps) != 1
            or overlaps[0][3] < 0.5
            or overlaps[0][2][4] == text
            or overlaps[0][2][3] - overlaps[0][2][1] > _READ_HEIGHT
        ):
            continue
        if not overlaps and word[3] - word[1] > _READ_HEIGHT:
            unplaced.append(word)
            continue
        # A modest margin keeps outer strokes while leaving full-screen content out.
        crops.append(
            image.crop(
                (
                    max(0, x - 10),
                    max(0, y - 10),
                    min(width, right + 10),
                    min(height, bottom + 10),
                )
            )
        )
        proposals.append((word, overlaps[0][:2] if overlaps else None))
    if not crops:
        return unplaced
    confirmations = _isolated_reads(crops, 8)
    for (word, match), reading in zip(proposals, confirmations, strict=True):
        if reading != word[4]:
            continue
        if match is None:
            lines[("sparse", len(lines))] = [word]
        else:
            line, index = match
            line[index] = (*line[index][:4], reading)
    return unplaced


def _reread_large_words(png, lines, unplaced):
    # A layout pass can repeatedly misread the same large glyph. Recognize the
    # word at a consistent glyph height, independent of the window's margins.
    targets = [
        (word, line, i)
        for line in lines.values()
        for i, word in enumerate(line)
        if word[3] - word[1] > _READ_HEIGHT
    ]
    targets.extend((word, None, None) for word in unplaced)
    if not targets:
        return
    # Keep auxiliary OCR bounded on canvases filled with oversized lettering.
    targets.sort(key=lambda target: target[0][3] - target[0][1], reverse=True)
    targets = targets[:32]
    crops = []
    with Image.open(io.BytesIO(png)) as image:
        for (x, y, right, bottom, _), _, _ in targets:
            height = bottom - y
            pad = round(height / 8)
            box = (
                max(0, x - pad),
                max(0, y - pad),
                min(image.width, right + pad),
                min(image.height, bottom + pad),
            )
            crop = image.crop(box)
            size = tuple(max(1, round(n * _READ_HEIGHT / height)) for n in crop.size)
            crops.append(crop.resize(size, Image.Resampling.LANCZOS))
    disputed = [
        (target, crop, reading)
        for target, crop, reading in zip(
            targets, crops, _isolated_reads(crops, 7), strict=True
        )
        if reading is not None and (target[1] is None or reading != target[0][4])
    ]
    if not disputed:
        return
    confirmations = _isolated_reads([crop for _, crop, _ in disputed], 8)
    for ((word, line, i), _, reading), confirmation in zip(
        disputed, confirmations, strict=True
    ):
        if reading == confirmation:
            corrected = (*word[:4], reading)
            if line is None:
                lines[("sparse", len(lines))] = [corrected]
            else:
                line[i] = corrected


def read_regions(png, size, bounds, *, foreground=False):
    # Automatic page segmentation for the desktop; one block for an isolated
    # window. Wide gaps within a foreground line commonly separate controls.
    lines = {}
    for row in _words(png, 6 if foreground else 3):
        word = _word(row, size)
        if word is not None:
            group = tuple(row[k] for k in ("block_num", "par_num", "line_num"))
            lines.setdefault(group, []).append(word)

    if foreground:
        unplaced = []
        try:
            unplaced = _corroborate_foreground(png, lines)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            _reread_large_words(png, lines, unplaced)
        except (OSError, subprocess.SubprocessError):
            pass  # Keep the original reading if the optional pass is unavailable.
    x0, y0, x1, y1 = bounds
    sx, sy = (x1 - x0) / size[0], (y1 - y0) / size[1]
    regions = []
    for words in lines.values():
        runs = [[]]
        for word in words:
            if foreground and runs[-1]:
                previous = runs[-1][-1]
                height = max(previous[3] - previous[1], word[3] - word[1])
                if word[0] - previous[2] > 2 * height:
                    runs.append([])
            runs[-1].append(word)
        for run in runs:
            left = x0 + math.floor(min(w[0] for w in run) * sx)
            top = y0 + math.floor(min(w[1] for w in run) * sy)
            right = min(x1, x0 + math.ceil(max(w[2] for w in run) * sx))
            bottom = min(y1, y0 + math.ceil(max(w[3] for w in run) * sy))
            regions.append(
                {
                    "name": " ".join(w[4] for w in run)[:240],
                    "rect": [left, top, right - left, bottom - top],
                    "source": "foreground-ocr" if foreground else "ocr-region",
                }
            )
    return regions


def foreground_regions(view):
    # Preserve native glyphs in compact windows. Only downsample large captures.
    image = view.image
    scale = min(1, 1280 / max(image.size))
    size = tuple(max(1, round(n * scale)) for n in image.size)
    buf = io.BytesIO()
    image.resize(size, Image.Resampling.LANCZOS).save(buf, "PNG")
    try:
        return read_regions(buf.getvalue(), size, view.rect, foreground=True)
    except (OSError, subprocess.SubprocessError):
        # The independently recognized desktop and the window title remain useful.
        return []


def same_region(a, b):
    x, y, w, h = a["rect"]
    u, v, s, t = b["rect"]
    ratio = _overlap((x, y, x + w, y + h), (u, v, u + s, v + t))
    # A native foreground reading owns the same physical label even if the
    # reduced desktop scan spelled it differently. Keep neighbouring controls.
    return ratio >= (0.5 if a["name"].casefold() == b["name"].casefold() else 0.8)
