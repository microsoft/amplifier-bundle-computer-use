import asyncio
import io
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest
from amplifier_module_tool_computer_use.backend import WindowInfo
from amplifier_module_tool_computer_use.desktop_ocr import (
    WindowView,
    _isolated_reads,
    foreground_regions,
    read_regions,
    window_view,
)
from amplifier_module_tool_computer_use.geometry import Display
from amplifier_module_tool_computer_use.target_clock import frame_clock
from amplifier_module_tool_computer_use.windows import (
    _FRAME_WINDOWS,
    WindowsBackend,
    capture_foreground_window,
)
from PIL import Image, ImageDraw, ImageFont
from test_observed_control import WindowsFrame, setup


def png(image):
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


@pytest.mark.parametrize(
    "change", ["stable", "focus", "input", "move", "title", "missing", "wrong_handle"]
)
def test_window_metadata_must_agree_across_the_same_capture(
    tmp_path, monkeypatch, change
):
    clock = WindowsFrame.clock
    path = tmp_path / "frame.png"
    info = {
        "handle": clock.foreground,
        "title": "Workspace",
        "rect": [-65, 50, 175, 160],
    }
    res = {
        "ok": True,
        "path": str(path),
        "input_before": clock.to_dict(),
        "input_after": clock.to_dict(),
        "window_before": info,
        "window_after": dict(info),
    }
    if change == "focus":
        res["input_after"] = replace(clock, foreground="5678").to_dict()
    elif change == "input":
        res["input_after"] = replace(clock, last_input_ms=90).to_dict()
    elif change == "move":
        res["window_after"]["rect"] = [-60, 50, 180, 160]
    elif change == "title":
        res["window_after"]["title"] = "Different document"
    elif change == "missing":
        del res["window_before"]
    elif change == "wrong_handle":
        res["window_before"]["handle"] = res["window_after"]["handle"] = "5678"

    def raw(action, **params):
        assert params["observe_input_context"] and params["observe_foreground"]
        path.write_bytes(b"same screen")
        return res

    backend = WindowsBackend.__new__(WindowsBackend)
    monkeypatch.setattr(backend, "raw", raw)
    monkeypatch.setattr(
        "amplifier_module_tool_computer_use.windows._translate", lambda p, flag: p
    )
    with frame_clock(), capture_foreground_window() as frames:
        assert backend.capture() == b"same screen"
    expected = WindowInfo(clock.foreground, "Workspace", rect=(-65, 50, 175, 160))
    assert frames == ([(expected, b"same screen")] if change == "stable" else [])
    assert not path.exists()


@pytest.mark.parametrize(
    "before,after,expected",
    [
        ("9821", "9821", "9821"),
        ("9821", "9822", None),
        ("9821", None, None),
        (None, None, None),
        ("0", "0", None),
        (True, True, None),
        ("bad", "bad", None),
    ],
)
def test_unverified_keyboard_focus_does_not_hide_a_verified_window(
    before, after, expected
):
    from amplifier_module_tool_computer_use.windows import _stable_frame_window

    window = {"handle": "1234", "title": "Inventory", "rect": [100, 80, 400, 320]}
    response = {
        "window_before": {**window, "keyboard_focus": before},
        "window_after": {**window, "keyboard_focus": after},
    }
    result = _stable_frame_window(response, "1234")
    assert result.handle == "1234" and result.keyboard_focus == expected


def test_off_monitor_pixels_and_native_geometry_mismatch_are_excluded():
    data = png(Image.new("RGB", (640, 480)))
    display = Display(640, 480, 320, 240, -640, -100)
    info = WindowInfo("1", "Panel", rect=(-700, -90, -600, 30))
    view = window_view([(info, data)], display)
    assert view.rect == (0, 5, 20, 65) and view.image.size == (40, 120)
    assert window_view([(replace(info, rect=(5, 5, 100, 50)), data)], display) is None
    assert window_view([(info, data)], replace(display, screen_width=1024)) is None
    assert window_view([(info, data)] * 2, display) is None


def test_columns_become_separate_targets_in_model_space(monkeypatch):
    header = (
        "level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    )
    rows = [
        "5\t1\t1\t1\t10\t20\t20\t12\t98\tNext",
        "5\t1\t1\t1\t34\t20\t20\t12\t98\titem",
        "5\t1\t1\t1\t120\t20\t40\t12\t99\tArchive",
    ]
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **kw: SimpleNamespace(stdout=(header + "\n".join(rows)).encode()),
    )
    regions = read_regions(
        png(Image.new("RGB", (200, 100))),
        (200, 100),
        (30, 80, 130, 130),
        foreground=True,
    )
    assert [(r["name"], r["rect"]) for r in regions] == [
        ("Next item", [35, 90, 22, 6]),
        ("Archive", [90, 90, 20, 6]),
    ]


@pytest.mark.parametrize(
    ("native", "expected"), [((377, 251), (377, 251)), ((1600, 800), (1280, 640))]
)
def test_foreground_recognition_preserves_native_pixels_and_caps_large_windows(
    monkeypatch, native, expected
):
    image = Image.new("RGB", native, "white")
    ImageDraw.Draw(image).text((12, 18), "Incoming shipment", fill="black")
    view = WindowView("Inventory", (30, 40, 250, 180), image, ())

    def check_pixels(png, size, bounds, *, foreground):
        with Image.open(io.BytesIO(png)) as captured:
            assert captured.size == size == expected
            if native == expected:
                assert captured.tobytes() == image.tobytes()
        assert bounds == view.rect and foreground
        return ["read"]

    monkeypatch.setattr(
        "amplifier_module_tool_computer_use.desktop_ocr.read_regions", check_pixels
    )
    assert foreground_regions(view) == ["read"]


@pytest.mark.parametrize(
    ("primary", "sparse", "isolated", "expected", "modes"),
    [
        ("817", "B17", "B17", "B17", [6, 11, 8]),
        (None, "B17", "B17", "B17", [6, 11, 8]),
        ("817", "B17", "817", "817", [6, 11, 8]),
        ("817", "B17", "timeout", "817", [6, 11, 8]),
        ("B17", "B17", None, "B17", [6, 11]),
        ("817", None, None, "817", [6, 11]),
    ],
)
def test_inventory_label_requires_corroboration_at_its_own_location(
    monkeypatch, primary, sparse, isolated, expected, modes
):
    image = Image.new("RGB", (300, 180), "white")
    ImageDraw.Draw(image).rectangle((101, 71, 106, 76), fill="black")
    seen = []
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"

    def recognize(argv, *, input, **kwargs):
        mode = int(argv[argv.index("--psm") + 1])
        seen.append(mode)
        if mode == 6:
            rows = [(1, 15, 20, 30, 12, "Dock"), (1, 58, 20, 23, 12, "Bay")]
            if primary is not None:
                rows.append((2, 100, 70, 64, 36, primary))
        elif mode == 11:
            with Image.open(io.BytesIO(input)) as enlarged:
                assert enlarged.size == (600, 360)
            rows = [(2, 200, 140, 128, 72, sparse)] if sparse is not None else []
        else:
            with Image.open(io.BytesIO(input)) as crop:
                assert crop.size == (148, 92)
                assert max(crop.getpixel((16, 16))) < 25
            if isolated == "timeout":
                raise subprocess.TimeoutExpired(argv, 5)
            rows = [(1, 10, 10, 128, 72, isolated)]
        body = "".join(
            f"5\t1\t1\t1\t{n}\t{x}\t{y}\t{w}\t{h}\t96\t{v}\n"
            for n, x, y, w, h, v in rows
        )
        return SimpleNamespace(stdout=(header + body).encode())

    monkeypatch.setattr(subprocess, "run", recognize)
    labels = read_regions(png(image), image.size, (0, 0, *image.size), foreground=True)
    assert [(r["name"], r["rect"]) for r in labels] == [
        ("Dock Bay", [15, 20, 66, 12]),
        (expected, [100, 70, 64, 36]),
    ]
    assert seen == modes


@pytest.mark.parametrize(
    ("block", "sparse", "line_read", "word_read", "expected"),
    [
        ("146", "146", "746", "746", "746"),
        ("B19", None, "B79", "B79", "B79"),
        ("146", "146", "146", None, "146"),
        ("North", "North", "Worth", "North", "North"),
        ("146", None, "746", "timeout", "146"),
        ("North", None, None, None, "North"),
        (None, "B19", "B79", "B79", "B79"),
        (None, "B19", "B79", "B19", None),
    ],
)
def test_large_labels_require_matching_reads_of_the_same_pixels(
    monkeypatch, block, sparse, line_read, word_read, expected
):
    from amplifier_module_tool_computer_use import desktop_ocr as ocr

    image = Image.new("RGB", (320, 180), "white")
    ImageDraw.Draw(image).rectangle((108, 68, 126, 87), fill="black")

    def layout(data, mode):
        label = block if mode == 6 else sparse
        if label is None:
            return []
        scale = 1 if mode == 6 else 2
        return [
            {
                "block_num": "1",
                "par_num": "1",
                "line_num": "1",
                "conf": "96",
                "left": 100 * scale,
                "top": 60 * scale,
                "width": 120 * scale,
                "height": 60 * scale,
                "text": label,
            }
        ]

    def isolated(crops, mode):
        (crop,) = crops
        assert 32 <= crop.height < 60
        assert crop.convert("L").getextrema() == (0, 255)
        value = line_read if mode == 7 else word_read
        if value == "timeout":
            raise subprocess.TimeoutExpired("tesseract", 5)
        return [value]

    monkeypatch.setattr(ocr, "_words", layout)
    monkeypatch.setattr(ocr, "_isolated_reads", isolated)
    labels = read_regions(png(image), image.size, (10, 20, 170, 110), foreground=True)
    assert [(r["name"], r["rect"]) for r in labels] == (
        [(expected, [60, 50, 60, 30])] if expected is not None else []
    )


def test_foreground_spelling_takes_precedence_only_at_the_same_location():
    from amplifier_module_tool_computer_use.desktop_ocr import same_region

    old = {"name": "North", "rect": [50, 50, 72, 37]}
    corrected = {"name": "Worth", "rect": [50, 50, 73, 37]}
    adjacent = {"name": "Worth", "rect": [115, 50, 73, 37]}
    assert same_region(old, corrected)
    assert not same_region(old, adjacent)


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Tesseract unavailable")
def test_real_ocr_preserves_large_inventory_labels_and_their_locations():
    image = Image.new("RGB", (450, 360), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=72)
    labels = [("746", 20), ("146", 120), ("North", 220)]
    for label, y in labels:
        draw.text((30, y), label, font=font, fill="black")
    regions = foreground_regions(
        WindowView("Inventory", (0, 0, *image.size), image, ())
    )
    for label, y in labels:
        (region,) = [r for r in regions if r["name"] == label]
        left, top, w, h = region["rect"]
        assert left < 55 < left + w and top < y + 45 < top + h


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Tesseract unavailable")
def test_batched_word_crops_keep_page_order():
    font = ImageFont.load_default(size=34)
    crops = [Image.new("RGB", (160, 65), "white") for _ in range(2)]
    for crop, text in zip(crops, ["Slate", "Birch"], strict=True):
        ImageDraw.Draw(crop).text((12, 10), text, font=font, fill="black")
    assert _isolated_reads(crops, 7) == ["Slate", "Birch"]


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Tesseract unavailable")
def test_real_ocr_reads_only_composited_pixels_inside_an_unmaximized_window():
    image = Image.new("RGB", (1400, 800), "navy")
    window = WindowInfo("27", "Inventory", rect=(250, 90, 570, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle(window.rect, fill="white")
    font = ImageFont.load_default(size=27)
    draw.text((265, 108), "Shipment ready", font=font, fill="black")
    draw.text((270, 163), "Hidden", font=font, fill="black")
    draw.rectangle((265, 158, 555, 218), fill="white")  # an opaque popup
    draw.text((269, 165), "Review", font=font, fill="black")
    draw.text((700, 110), "Outside", font=font, fill="white")
    view = window_view([(window, png(image))], Display(1400, 800, 700, 400))
    text = " ".join(region["name"] for region in foreground_regions(view))
    assert "Shipment ready" in text and "Review" in text
    assert "Outside" not in text and "Hidden" not in text


@pytest.fixture
def run_coroutine():
    # Other suites use the policy's current loop. A private factory preserves it.
    with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
        yield runner.run


@pytest.mark.parametrize(
    "change,expected",
    [
        ("none", "completed"),
        ("background", "completed"),
        ("early_background", "completed"),
        ("edge", "completed"),
        ("edge_background", "stale"),
        ("desktop_target", "stale"),
        ("native_pixel", "stale"),
        ("occlusion", "stale"),
        ("window", "stale"),
        ("window_title", "stale"),
        ("window_bounds", "stale"),
        ("input", "stale"),
        ("missing", "stale"),
        ("denied", "denied"),
    ],
)
@pytest.mark.parametrize("operation,count", [("CLICK", 1), ("DOUBLE_CLICK", 2)])
def test_new_clicks_revalidate_native_pixels_and_window_after_approval(
    monkeypatch, change, expected, operation, count, run_coroutine
):
    class Desktop(WindowsFrame):
        window = WindowInfo("1234", "Inventory", rect=(100, 80, 400, 320))
        native = Image.new("RGB", (800, 600), "white")

        def capture(self, region=None):
            frames = _FRAME_WINDOWS.get()
            if frames is not None and self.window is not None:
                frames.append((self.window, png(self.native)))
            model = super().capture(region)
            # One native change is too fine to survive model scaling. In the
            # other cases both captures show the same composited desktop.
            return model if change == "native_pixel" else png(self.native)

    backend = Desktop()
    tool, _ = setup(backend=backend)
    header = (
        "level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    )

    def ocr(argv, **kwargs):
        mode = "3" if change == "desktop_target" else "6"
        x, width = (299, 1) if change.startswith("edge") else (20, 40)
        row = f"5\t1\t1\t1\t{x}\t20\t{width}\t20\t95\tOpen" if mode in argv else ""
        return SimpleNamespace(stdout=(header + row).encode())

    monkeypatch.setattr("subprocess.run", ocr)
    observed = run_coroutine(tool.execute({"action": "observe"})).output
    assert observed["state"]["foreground"]["title"] == "Inventory"
    assert observed["state"]["text"] == "Open"
    assert "Inventory" not in observed["state"]["text"]
    target = observed["state"]["elements"][0]
    rect = [120, 100, 40, 20]
    if change.startswith("edge"):
        rect = [399, 100, 1, 20]  # center rounds to the exclusive window edge
    if change == "desktop_target":
        rect = [20, 20, 40, 20]
    assert target["rect"] == rect
    (candidate,) = [
        row
        for row in observed["candidates"]
        if row["operation"] == operation and row.get("target") == target["id"]
    ]

    if change == "early_background":
        backend.native.putpixel((733, 585), (0, 0, 0))

    async def approve(_action, _binding):
        if change in ("background", "edge_background", "desktop_target"):
            ImageDraw.Draw(backend.native).rectangle((723, 577, 740, 591), fill="black")
        if change == "occlusion":
            ImageDraw.Draw(backend.native).rectangle((120, 100, 160, 120), fill="grey")
        if change == "native_pixel":
            backend.native.putpixel((101, 82), (254, 255, 255))
        if change == "window":
            backend.window = replace(backend.window, handle="4321")
        if change == "window_title":
            backend.window = replace(backend.window, title="New document")
        if change == "window_bounds":
            backend.window = replace(backend.window, rect=(100, 80, 402, 320))
        if change == "input":
            backend.clock = replace(backend.clock, last_input_ms=99)
        if change == "missing":
            backend.window = None
        return change != "denied"

    tool._write_approval = approve
    result = run_coroutine(
        tool.execute(
            {
                "action": "act",
                "revision": observed["revision"],
                "candidate": candidate["id"],
            }
        )
    )
    assert result.output["status"] == expected
    details = {
        "native_pixel": "window pixels changed",
        "occlusion": "window pixels changed",
        "window": "window handle changed",
        "window_title": "window title changed",
        "window_bounds": "window rect changed",
        "input": "input context changed",
        "missing": "capture unavailable",
    }
    if change in details:
        assert details[change] in result.output["detail"]
    x, y, w, h = rect
    click = ("click", round(x + w / 2), round(y + h / 2), "left", count)
    assert backend.calls == ([click] if expected == "completed" else [])


@pytest.mark.parametrize(
    "change,expected",
    [
        ("background", "completed"),
        ("child_focus", "stale"),
        ("lost_focus", "stale"),
        ("window", "stale"),
        ("content", "stale"),
        ("other_input", "stale"),
        ("no_focus_background", "stale"),
        ("no_focus_unchanged", "completed"),
        ("partly_off_monitor", "stale"),
    ],
)
def test_typing_requires_the_observed_keyboard_destination(
    monkeypatch, run_coroutine, change, expected
):
    window = SimpleNamespace(
        handle="1234",
        title="Inventory",
        rect=(-50, 80, 400, 320)
        if change == "partly_off_monitor"
        else (100, 80, 400, 320),
        keyboard_focus=None if change.startswith("no_focus") else "9821",
    )

    class Desktop(WindowsFrame):
        native = Image.new("RGB", (800, 600), "white")

        def capture(self, region=None):
            super().capture(region)
            data = png(self.native)
            frames = _FRAME_WINDOWS.get()
            if frames is not None:
                frames.append((window, data))
            return data

    backend = Desktop()
    tool, _ = setup(backend=backend)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: SimpleNamespace(stdout=b""))
    observed = run_coroutine(tool.execute({"action": "observe"})).output

    async def approve(_action, _binding):
        if change in ("background", "no_focus_background", "partly_off_monitor"):
            backend.native.putpixel((780, 570), (0, 0, 0))
        elif change == "child_focus":
            window.keyboard_focus = "9822"
        elif change == "lost_focus":
            window.keyboard_focus = None
        elif change == "window":
            window.handle = "5000"
        elif change == "content":
            backend.native.putpixel((132, 90), (0, 0, 0))
        elif change == "other_input":
            backend.clock = replace(backend.clock, last_input_ms=99)
        return True

    tool._write_approval = approve
    result = run_coroutine(
        tool.execute(
            {
                "action": "act",
                "revision": observed["revision"],
                "candidate": "focused:type",
                "text": "a",
            }
        )
    )
    assert result.output["status"] == expected
    assert bool(backend.calls) == (expected == "completed")


@pytest.mark.parametrize("operation", ["CLICK", "TYPE_TEXT"])
@pytest.mark.parametrize("target_changed", [False, True])
def test_observed_pixels_include_the_canonical_disclosure_band(
    monkeypatch, run_coroutine, operation, target_changed
):
    from amplifier_module_tool_computer_use import _ChannelBandState
    from test_band_lifetime_alt_a import _FakeOverlay

    overlay = _FakeOverlay()
    shown_at_capture = []
    window = WindowInfo(
        "1234", "Inventory", rect=(60, 0, 380, 320), keyboard_focus="5678"
    )

    class Desktop(WindowsFrame):
        changed = False

        def capture(self, region=None):
            super().capture(region)
            pixels = Image.new("RGB", (800, 600), "white")
            if overlay.shown:
                ImageDraw.Draw(pixels).rectangle((0, 0, 799, 15), fill="gold")
            if self.changed:
                pixels.putpixel((160, 100), (0, 0, 0))
            frame = png(pixels)
            frames = _FRAME_WINDOWS.get()
            if frames is not None:
                shown_at_capture.append(overlay.shown)
                frames.append((window, frame))
            return frame

    backend = Desktop()
    tool, _ = setup(backend=backend)
    tool._announcement = overlay
    tool._band_state = _ChannelBandState()
    monkeypatch.setattr(
        "amplifier_module_tool_computer_use.observed_control.read_regions",
        lambda *a: [],
    )
    monkeypatch.setattr(
        "amplifier_module_tool_computer_use.observed_control.foreground_regions",
        lambda view: [
            {"name": "Review", "rect": [150, 95, 20, 10], "source": "foreground-ocr"}
        ],
    )
    observed = run_coroutine(tool.execute({"action": "observe"})).output
    selection = next(c for c in observed["candidates"] if c["operation"] == operation)
    assert not overlay.shown

    async def approve(_action, _binding):
        backend.changed = target_changed
        return True

    tool._write_approval = approve
    result = run_coroutine(
        tool.execute(
            {
                "action": "act",
                "revision": observed["revision"],
                "candidate": selection["id"],
                **({"text": "a"} if operation == "TYPE_TEXT" else {}),
            }
        )
    )
    assert result.output["status"] == ("stale" if target_changed else "completed")
    assert shown_at_capture and all(shown_at_capture)
    assert not overlay.shown and tool._band_state.depth == 0
    assert bool(backend.calls) == (not target_changed)
