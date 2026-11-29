"""Observed selection keeps canonical approval, freshness, and read-only gates."""

import asyncio
import io
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from amplifier_module_tool_computer_use import ComputerTool
from amplifier_module_tool_computer_use.observed_control import (
    CURRENT_PROOF,
    ObservedControl,
    StaleObservation,
)
from amplifier_module_tool_computer_use.target_clock import (
    FRAME_CLOCK,
    TargetObservation,
    frame_clock,
)
from amplifier_module_tool_computer_use.windows import WindowsBackend
from PIL import Image
from test_computer_tool_coexistence import _FakeBackend


class Backend(_FakeBackend):
    def __init__(self):
        super().__init__()
        self.color = "white"

    def capture(self, region=None):
        buf = io.BytesIO()
        Image.new("RGB", (800, 600), self.color).save(buf, format="PNG")
        return buf.getvalue()


def setup(config=None, *, backend=None):
    backend = backend or Backend()
    tool = ComputerTool(backend, {"gate_writes": True, **(config or {})})
    tool.resolve_display()
    tool._ensure_announced()
    tool._observed_control = ObservedControl(tool)
    # Supply observed candidates independently of OCR recognition quality.
    raw, digest, w, h = tool._observed_control.capture(tool._binding)
    observed = {
        "revision": "proof",
        "state": {"elements": [{"id": "button", "rect": [10, 20, 100, 30]}]},
        "candidates": [{"id": "click", "operation": "CLICK", "target": "button"}],
        "created_at": time.monotonic(),
    }
    tool._observed_control.observations["proof"] = {
        "observation": observed,
        "binding": tool._binding,
        "digest": digest,
    }
    return tool, backend


async def act(tool):
    return await tool.execute(
        {"action": "act", "revision": "proof", "candidate": "click"}
    )


@pytest.mark.asyncio
async def test_cancelled_observation_keeps_disclosure_until_capture_exits(monkeypatch):
    from amplifier_module_tool_computer_use import _ChannelBandState
    from test_band_lifetime_alt_a import _FakeOverlay

    tool, _ = setup()
    overlay = _FakeOverlay()
    tool._announcement = overlay
    tool._band_state = _ChannelBandState()
    entered, finish, lowered = threading.Event(), threading.Event(), threading.Event()
    hide = overlay.hide

    def lower():
        hide()
        lowered.set()

    def read(_binding):
        entered.set()
        assert finish.wait(5)
        raise RuntimeError("capture interrupted")

    monkeypatch.setattr(overlay, "hide", lower)
    monkeypatch.setattr(tool._observed_control, "observe", read)
    task = asyncio.create_task(tool.execute({"action": "observe"}))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert overlay.shown and tool._band_state.depth == 1
    finally:
        finish.set()
    assert await asyncio.to_thread(lowered.wait, 3)
    assert not overlay.shown and tool._band_state.depth == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "source"),
    [("linux-x11", "local-x11-ocr"), ("windows-wsl2", "local-windows-wsl2-ocr")],
)
async def test_local_observe_and_act_share_the_canonical_display(
    platform, source, monkeypatch
):
    backend = Backend()
    backend.name = platform
    tool = ComputerTool(backend, {"max_edge": 400, "gate_writes": True})
    tool.resolve_display()
    tool._observed_control = ObservedControl(tool)

    def recognize(command, *, input, **kwargs):
        assert command[0] == "tesseract"
        with Image.open(io.BytesIO(input)) as image:
            assert image.size == (400, 300)
        return SimpleNamespace(
            stdout=(
                b"level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                b"5\t1\t1\t1\t10\t15\t40\t20\t99\tExample\n"
            )
        )

    monkeypatch.setattr("subprocess.run", recognize)
    result = await tool.execute({"action": "observe"})
    assert result.success, result.error
    observed = result.output
    assert observed["state"]["source"] == source
    assert observed["state"]["text"] == "Example"
    assert observed["state"]["elements"][0]["rect"] == [10, 15, 40, 20]
    clicks = [c for c in observed["candidates"] if c["operation"] == "CLICK"]
    assert len(clicks) == 1
    assert not backend.calls

    approved = []

    async def approve(prepared, binding):
        approved.append(prepared)
        return True

    tool._write_approval = approve
    result = await tool.execute(
        {
            "action": "act",
            "revision": observed["revision"],
            "candidate": clicks[0]["id"],
        }
    )
    assert result.output["status"] == "completed"
    assert approved == [{"action": "left_click", "coordinate": [30, 25]}]
    assert backend.calls == [("click", 60, 50, "left", 1)]
    (double_click,) = [
        c for c in observed["candidates"] if c["operation"] == "DOUBLE_CLICK"
    ]
    assert double_click["target"] == clicks[0]["target"]
    result = await tool.execute(
        {
            "action": "act",
            "revision": observed["revision"],
            "candidate": double_click["id"],
        }
    )
    assert result.output["status"] == "completed"
    assert approved[-1] == {"action": "double_click", "coordinate": [30, 25]}
    assert backend.calls[-1] == ("click", 60, 50, "left", 2)
    launcher = [c for c in observed["candidates"] if c.get("key") == "win"]
    if platform == "windows-wsl2":
        assert len(launcher) == 1
        result = await tool.execute(
            {
                "action": "act",
                "revision": observed["revision"],
                "candidate": launcher[0]["id"],
            }
        )
        assert result.output["status"] == "completed"
        assert approved[-1] == {"action": "key", "text": "win"}
        assert backend.calls[-1] == ("key", "win")
    else:
        assert not launcher


@pytest.mark.parametrize(
    ("platform", "remote"),
    [("windows-wsl2", True), ("linux-x11", True), ("macos", False)],
)
def test_unsupported_observation_rejects_before_capture(platform, remote):
    backend = Backend()
    backend.name = platform
    tool = ComputerTool(backend, {})
    tool.resolve_display()
    tool._binding = replace(tool._binding, is_remote=remote)
    backend.capture = lambda *_: pytest.fail(
        "unsupported observation captured the screen"
    )
    with pytest.raises(RuntimeError, match="local"):
        ObservedControl(tool).capture(tool._binding)


def test_binding_change_during_capture_discards_the_pixels(monkeypatch):
    backend = Backend()
    tool = ComputerTool(backend, {})
    tool.resolve_display()
    capture = backend.capture

    def replacement_during_capture(region=None):
        tool._binding = replace(tool._binding)
        return capture(region)

    monkeypatch.setattr(backend, "capture", replacement_during_capture)
    with pytest.raises(StaleObservation):
        ObservedControl(tool).capture(tool._binding)


class WindowsFrame(Backend):
    name = "windows-wsl2"
    clock = TargetObservation("boot-logon", 100, 50, "1234")

    def capture(self, region=None):
        samples = FRAME_CLOCK.get()
        if samples is not None and self.clock is not None:
            samples.append(self.clock)
        return super().capture(region)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "repaint",
        "foreground",
        "input",
        "logon",
        "regressed",
        "unavailable",
        "revoked",
        "expired",
    ],
)
async def test_start_key_validates_the_windows_input_context(monkeypatch, change):
    backend = WindowsFrame()
    tool, _ = setup(backend=backend)
    monkeypatch.setattr(
        "subprocess.run", lambda *args, **kwargs: SimpleNamespace(stdout=b"")
    )
    first = (await tool.execute({"action": "observe"})).output
    args = {"action": "act", "revision": first["revision"], "candidate": "key:win"}
    second = (await tool.execute({"action": "observe"})).output
    assert second["revision"] != first["revision"]

    approved = []

    async def approve(prepared, binding):
        approved.append(prepared)
        if change == "revoked":
            backend.clock = replace(backend.clock, foreground="0")
        return True

    tool._write_approval = approve
    if change == "repaint":
        backend.color = "blue"
        backend.clock = replace(backend.clock, now_ms=103)
    elif change in ("foreground", "input", "logon", "regressed"):
        update = {
            "foreground": {"foreground": "2345"},
            "input": {"last_input_ms": 70},
            "logon": {"epoch": "other-logon"},
            "regressed": {"now_ms": 97},
        }
        backend.clock = replace(backend.clock, **update[change])
    elif change == "unavailable":
        backend.clock = None
    elif change == "expired":
        tool._observed_control.observations[first["revision"]]["observation"][
            "created_at"
        ] -= 20
    result = await tool.execute(args)
    if change == "repaint":
        assert result.output["status"] == "completed"
        assert approved == [{"action": "key", "text": "win"}]
        assert backend.calls == [("key", "win")]
    else:
        assert result.output["status"] == "stale"
        assert not backend.calls
        assert bool(approved) == (change == "revoked")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate", ["key:Return", "focused:type", "scroll:down", "key:win"]
)
async def test_only_proven_shell_key_survives_a_repaint(monkeypatch, candidate):
    backend = WindowsFrame()
    if candidate == "key:win":
        backend.clock = None
    tool, _ = setup(backend=backend)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: SimpleNamespace(stdout=b""))
    observed = (await tool.execute({"action": "observe"})).output
    backend.color = "grey"
    result = await tool.execute(
        {
            "action": "act",
            "candidate": candidate,
            "revision": observed["revision"],
            "text": "example",
        }
    )
    assert result.output["status"] == "stale"
    assert result.output["detail"] == "Screen changed since selection"
    assert not backend.calls


def test_windows_capture_collects_native_samples_only_for_the_requested_frame(
    monkeypatch, tmp_path
):
    backend = WindowsBackend.__new__(WindowsBackend)
    clock = WindowsFrame.clock
    path = tmp_path / "capture.png"
    calls = []
    response = {
        "ok": True,
        "path": str(path),
        "input_before": clock.to_dict(),
        "input_after": replace(clock, now_ms=102).to_dict(),
    }

    def raw(action, **params):
        calls.append((action, params))
        path.write_bytes(b"frame")
        return response

    monkeypatch.setattr(backend, "raw", raw)
    monkeypatch.setattr(
        "amplifier_module_tool_computer_use.windows._translate", lambda p, flag: p
    )
    with frame_clock() as samples:
        assert backend.capture((0, 0, 800, 600)) == b"frame"
        assert samples == [replace(clock, now_ms=102)]
    assert backend.capture() == b"frame"
    assert calls == [
        ("zoom", {"coordinate": [0, 0, 800, 600], "observe_input_context": True}),
        ("screenshot", {}),
    ]
    assert not path.exists()

    response["input_after"] = replace(clock, foreground="932").to_dict()
    with frame_clock() as changed:
        backend.capture()
        assert changed == [None]
    response.pop("input_before")
    with frame_clock() as unavailable:
        backend.capture()
        assert unavailable == []


def test_only_observed_start_sends_the_native_predispatch_condition(monkeypatch):
    backend = WindowsBackend.__new__(WindowsBackend)
    calls = []

    def raw(action, **params):
        calls.append((action, params))
        return {"ok": True}

    monkeypatch.setattr(backend, "raw", raw)
    tool, _ = setup()
    tool._binding = replace(tool._binding, backend=backend)
    proof = {
        "owner": tool._observed_control,
        "saved": {"binding": tool._binding},
        "active": True,
        "launcher_clock": WindowsFrame.clock,
    }
    token = CURRENT_PROOF.set(proof)
    try:
        backend.key("win")
        backend.key("Return")
        proof["active"] = False
        with pytest.raises(StaleObservation):
            backend.key("win")
    finally:
        CURRENT_PROOF.reset(token)
    backend.key("win")
    assert calls == [
        ("key", {"text": "win", "observed_launcher": WindowsFrame.clock.to_dict()}),
        ("key", {"text": "Return"}),
        ("key", {"text": "win"}),
    ]


@pytest.mark.asyncio
async def test_exact_canonical_action_is_approved_before_click():
    tool, backend = setup()
    seen = []

    async def approve(prepared, binding):
        seen.append(prepared)
        return True

    tool._write_approval = approve
    result = await act(tool)
    assert result.success and result.output["status"] == "completed"
    assert seen == [{"action": "left_click", "coordinate": [60, 35]}]
    assert backend.calls == [("click", 60, 35, "left", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["denied", "read_only", "missing_approval"])
@pytest.mark.parametrize("platform", ["linux-x11", "windows-wsl2"])
async def test_existing_gate_prevents_observed_write(mode, platform):
    backend = Backend()
    backend.name = platform
    tool, backend = setup({"read_only": mode == "read_only"}, backend=backend)
    if mode != "missing_approval":

        async def approve(prepared, binding):
            return mode != "denied"

        tool._write_approval = approve
    result = await act(tool)
    assert result.output["status"] == "denied" and not backend.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["linux-x11", "windows-wsl2"])
async def test_screen_change_during_approval_stops_before_input(platform):
    backend = Backend()
    backend.name = platform
    tool, backend = setup(backend=backend)

    async def approve(prepared, binding):
        backend.color = "black"
        return True

    tool._write_approval = approve
    result = await act(tool)
    assert result.output == {
        "status": "stale",
        "reason": "canonical_computer_StaleObservation",
        "detail": "Screen changed since selection",
    }
    assert not backend.calls


@pytest.mark.asyncio
async def test_presence_wait_precedes_final_observation_check():
    tool, backend = setup()

    class Guard:
        def check_start_permission(self):
            pass

        def bind_target(self):
            pass

        def before_event(self, **kw):
            backend.color = "black"

        def after_event(self):
            pass

        def release_target(self):
            pass

    tool._coexistence_guard = Guard()
    # Policy installation replaces the binding; re-observe that intended target.
    tool._observed_control.observations["proof"]["binding"] = tool._binding

    async def approve(prepared, binding):
        return True

    tool._write_approval = approve
    result = await act(tool)
    assert result.output["status"] == "stale" and not backend.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["repaint", "expired", "retargeted", "retargeted_during_wait"]
)
async def test_observed_wait_allows_repainting_on_the_bound_desktop(monkeypatch, case):
    tool, backend = setup({"read_only": True})
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: SimpleNamespace(stdout=b""))
    observation = (await tool.execute({"action": "observe"})).output
    saved = tool._observed_control.observations[observation["revision"]]
    backend.color = "black"
    if case == "expired":
        saved["observation"]["created_at"] -= 20
    elif case == "retargeted":
        saved["binding"] = object()
    elif case == "retargeted_during_wait":
        run = tool._run

        def switch_target(action, *args, **kwargs):
            if action == "wait":
                tool._binding = replace(tool._binding)
            return run(action, *args, **kwargs)

        monkeypatch.setattr(tool, "_run", switch_target)
    result = await tool.execute(
        {"action": "act", "revision": observation["revision"], "candidate": "wait"}
    )
    assert result.output["status"] == ("completed" if case == "repaint" else "stale")
    assert not backend.calls


@pytest.mark.asyncio
async def test_expired_observation_unobserved_candidate_and_remote_target():
    tool, backend = setup()
    tool._observed_control.observations["proof"]["observation"]["created_at"] -= 20
    assert (await act(tool)).output["status"] == "stale"
    assert (
        await tool.execute(
            {"action": "act", "revision": "invented", "candidate": "click"}
        )
    ).output["status"] == "stale"
    assert not backend.calls


def test_extension_is_absent_by_default():
    tool = ComputerTool(Backend(), {})
    assert "observe" not in tool.input_schema["properties"]["action"]["enum"]
    assert tool._observed_control is None


@pytest.mark.asyncio
async def test_approval_reading_time_keeps_exact_unchanged_target():
    tool, backend = setup()

    async def approve(prepared, binding):
        tool._observed_control.observations["proof"]["observation"]["created_at"] -= 20
        return True

    tool._write_approval = approve
    assert (await act(tool)).output["status"] == "completed"
    assert backend.calls == [("click", 60, 35, "left", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate,canonical",
    [
        (
            {"id": "key", "operation": "KEY", "key": "Tab"},
            {"action": "key", "text": "Tab"},
        ),
        (
            {"id": "text", "operation": "TYPE_TEXT"},
            {"action": "type", "text": "Example"},
        ),
        (
            {"id": "scroll", "operation": "SCROLL", "direction": "down"},
            {"action": "scroll", "scroll_direction": "down", "scroll_amount": 3},
        ),
    ],
)
async def test_observed_keyboard_and_scroll_keep_canonical_approval(
    candidate, canonical
):
    tool, backend = setup()
    seen = []
    tool._observed_control.observations["proof"]["observation"]["candidates"] = [
        candidate
    ]

    async def deny(prepared, binding):
        seen.append(prepared)
        return False

    tool._write_approval = deny
    result = await tool.execute(
        {
            "action": "act",
            "revision": "proof",
            "candidate": candidate["id"],
            "text": "Example",
        }
    )
    assert (
        result.output["status"] == "denied"
        and seen == [canonical]
        and not backend.calls
    )


class TypingBackend(Backend):
    """Fake only input, retaining the local backend's per-character guard order."""

    def type_text(self, text, guard=None):
        for char in text:
            if guard is not None:
                guard.before_event()
            self.calls.append(("character", char))
            # Successful input changes the captured screen, as a real field does.
            self.color = "black"
            if guard is not None:
                guard.after_event()


class TypingGuard:
    def __init__(self):
        self.events = []
        self.on_before = lambda: None
        self.presence = SimpleNamespace(guard_ms=10)

    def check_start_permission(self):
        self.events.append("start")

    def bind_target(self):
        self.events.append("bind")

    def before_event(self, **kwargs):
        self.events.append("before")
        self.on_before()

    def after_event(self):
        self.events.append("after")

    def release_target(self):
        self.events.append("release")


def setup_typing(*, guarded, pacing=1):
    tool, backend = setup({"type_pacing_ms": pacing}, backend=TypingBackend())
    guard = TypingGuard() if guarded else None
    tool._coexistence_guard = guard
    saved = tool._observed_control.observations["proof"]
    saved["binding"] = tool._binding
    saved["observation"]["candidates"] = [{"id": "text", "operation": "TYPE_TEXT"}]
    return tool, backend, guard


async def type_observed(tool):
    return await tool.execute(
        {"action": "act", "revision": "proof", "candidate": "text", "text": "Ada"}
    )


def change_typing_authority(change, tool, backend):
    if change == "screen":
        backend.color = "black"
    elif change == "revoked":
        CURRENT_PROOF.get()["active"] = False
    elif change == "retarget":
        tool._backend = TypingBackend()


@pytest.mark.asyncio
@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("change", ["screen", "revoked", "retarget", "unchanged"])
async def test_observed_typing_rechecks_after_delayed_approval(guarded, change):
    tool, backend, guard = setup_typing(guarded=guarded)
    waiting, resume = asyncio.Event(), asyncio.Event()
    seen = []

    async def approve(prepared, binding):
        seen.append(prepared)
        waiting.set()
        await resume.wait()
        # An initially fresh observation may survive a long human reading pause.
        tool._observed_control.observations["proof"]["observation"]["created_at"] -= 20
        change_typing_authority(change, tool, backend)
        return True

    tool._write_approval = approve
    task = asyncio.create_task(type_observed(tool))
    await asyncio.wait_for(waiting.wait(), timeout=2)
    assert not backend.calls and not task.done()
    resume.set()
    result = await asyncio.wait_for(task, timeout=2)
    assert seen == [{"action": "type", "text": "Ada"}]
    if change == "unchanged":
        assert result.output["status"] == "completed"
        assert backend.calls == [("character", char) for char in "Ada"]
        if guarded:
            assert guard.events == ["start", "bind"] + ["before", "after"] * 3 + [
                "release"
            ]
    else:
        assert result.output["status"] == (
            "unknown" if change == "retarget" else "stale"
        )
        assert not backend.calls and not tool._backend.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["screen", "revoked", "retarget"])
async def test_observed_typing_rechecks_after_first_presence_wait(change):
    tool, backend, guard = setup_typing(guarded=True)
    guard.on_before = lambda: change_typing_authority(change, tool, backend)

    async def approve(prepared, binding):
        return True

    tool._write_approval = approve
    result = await type_observed(tool)
    assert result.output["status"] == "stale"
    assert not backend.calls and not tool._backend.calls
    assert guard.events == ["start", "bind", "before", "release"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pacing", [0, 1])
async def test_observed_typing_allows_its_own_screen_changes(pacing):
    tool, backend, guard = setup_typing(guarded=True, pacing=pacing)

    async def approve(prepared, binding):
        return True

    tool._write_approval = approve
    result = await type_observed(tool)
    assert result.output["status"] == "completed"
    assert backend.calls == [("character", char) for char in "Ada"]
    assert guard.events == ["start", "bind"] + ["before", "after"] * 3 + ["release"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoked", "retarget", "presence"])
@pytest.mark.parametrize("pacing", [0, 1])
async def test_observed_typing_stops_between_characters_without_replaying(
    change, pacing
):
    tool, backend, guard = setup_typing(guarded=True, pacing=pacing)

    def interrupt_after_first_character():
        if backend.calls:
            if change == "presence":
                raise RuntimeError("human presence interrupted typing")
            change_typing_authority(change, tool, backend)

    guard.on_before = interrupt_after_first_character

    async def approve(prepared, binding):
        return True

    tool._write_approval = approve
    result = await type_observed(tool)
    assert result.output["status"] == "unknown"
    assert backend.calls == [("character", "A")]
    assert guard.events == ["start", "bind", "before", "after", "before", "release"]
    if change == "retarget":
        assert not tool._backend.calls
