"""Opt-in local OCR observations for bounded selectors; execution stays in computer.

OCR single and double clicks, focused typing, bounded key presses and scrolling are exposed.
OCR and focused input depend on the observed pixels. The standalone Windows
Start key targets the shell and can use a native input-context observation.
Typing's own changes are allowed after input starts.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import secrets
import time
from contextvars import ContextVar

from amplifier_core import ToolResult
from PIL import Image

from .desktop_ocr import foreground_regions, read_regions, same_region, window_view
from .target_clock import frame_clock
from .windows import capture_foreground_window

CURRENT_PROOF = ContextVar("computer_observed_proof", default=None)
LOCAL_OCR_SOURCES = {
    "linux-x11": "local-x11-ocr",
    "windows-wsl2": "local-windows-wsl2-ocr",
}
REGION_CLICK_ACTIONS = {"CLICK": "left_click", "DOUBLE_CLICK": "double_click"}


class StaleObservation(RuntimeError):
    pass


def check_observed_proof(binding):
    """Called by the canonical executor after approval/presence waits, before input."""
    proof = CURRENT_PROOF.get()
    if proof is not None:
        proof["owner"].validate(proof, binding)


def observed_typing_guard(guard, binding):
    """Wrap only observed typing, preserving the ordinary guard unchanged."""
    proof = CURRENT_PROOF.get()
    if proof is None:
        return guard
    return _ObservedTypingGuard(guard, binding, proof)


class _ObservedTypingGuard:
    def __init__(self, guard, binding, proof):
        self.guard = guard
        self.binding = binding
        self.proof = proof
        self.started = False

    def before_event(self, **kwargs):
        # The canonical guard may wait for human presence or target availability.
        # Validate only AFTER it returns and immediately before backend input.
        self.guard.before_event(**kwargs)
        if not self.started:
            self.proof["owner"].validate(self.proof, self.binding)
        else:
            try:
                self.proof["owner"].validate_authority(self.proof, self.binding)
            except StaleObservation as exc:
                # A prefix may already have landed: report unknown, never stale
                # (which could invite a retry of the entire string).
                raise RuntimeError(
                    "Observed typing interrupted after input began"
                ) from exc
        self.started = True

    def after_event(self):
        self.guard.after_event()

    def target_clock_event(self):
        from .target_clock import guarded_target_call

        return guarded_target_call(self.guard)


class ObservedControl:
    def __init__(self, computer):
        self.computer = computer
        self.observations = {}
        self.lock = asyncio.Lock()

    def _read_with_disclosure(self, read, *args):
        # The canonical executor raises the operator's band before final
        # validation. Observe and preflight under the same composited pixels.
        # The synchronous worker owns this lease through capture or cancellation.
        token = self.computer._band_enter()
        try:
            return read(*args)
        finally:
            self.computer._band_exit(token)

    def capture(self, binding):
        if binding.is_remote or binding.backend.name not in LOCAL_OCR_SOURCES:
            raise RuntimeError(
                "Observed control requires a local Linux X11 or Windows WSL2 desktop"
            )
        if self.computer._binding is not binding:
            raise StaleObservation("Target changed")
        with self.computer._episode_admission("screenshot", binding):
            _, encoded = self.computer._run("screenshot", {}, binding=binding)
        if self.computer._binding is not binding:
            raise StaleObservation("Target changed during capture")
        raw = base64.b64decode(encoded)
        with Image.open(io.BytesIO(raw)) as img:
            fingerprint = hashlib.sha256(img.convert("RGB").tobytes()).hexdigest()
            width, height = img.size
        # Refuse a capture whose dimensions differ from executor model geometry.
        if (width, height) != (
            binding.display.model_width,
            binding.display.model_height,
        ):
            raise RuntimeError(
                "Capture geometry does not match the execution coordinate space"
            )
        return raw, fingerprint, width, height

    def observe(self, binding):
        with frame_clock() as samples, capture_foreground_window() as frames:
            raw, digest, width, height = self.capture(binding)
        desktop = read_regions(raw, (width, height), (0, 0, width, height))
        view = window_view(frames, binding.display)
        local = (
            foreground_regions(view)[:121]
            if view and view.rect != (0, 0, width, height)
            else []
        )
        other = [
            region
            for region in desktop
            if not any(same_region(region, word) for word in local)
        ]
        # Keep desktop navigation available when a foreground window is dense.
        regions = local[: 120 - min(60, len(other))] + other
        elements, candidates = [], []
        for region in regions[:120]:
            identity = "ocr-" + str(len(elements))
            elements.append({"id": identity, **region})
            for operation in REGION_CLICK_ACTIONS:
                candidates.append(
                    {
                        "id": identity + ":" + operation.lower(),
                        "operation": operation,
                        "name": region["name"],
                        "target": identity,
                    }
                )
        candidates.append(
            {
                "id": "focused:type",
                "operation": "TYPE_TEXT",
                "name": "Type into the currently focused field; first focus the intended field",
            }
        )
        candidates.extend(
            {"id": "key:" + key, "operation": "KEY", "name": "Press " + key, "key": key}
            for key in (
                "Tab",
                "Return",
                "Escape",
                "ctrl+a",
                "ctrl+s",
                "BackSpace",
                "Down",
                "Up",
            )
        )
        if binding.backend.name == "windows-wsl2" and (
            not samples or samples[0] is not None
        ):
            candidates.append(
                {
                    "id": "key:win",
                    "operation": "KEY",
                    "name": "Open or close the Windows Start menu",
                    "key": "win",
                }
            )
        candidates.extend(
            {
                "id": "scroll:" + direction,
                "operation": "SCROLL",
                "name": "Scroll " + direction,
                "direction": direction,
            }
            for direction in ("up", "down")
        )
        candidates.extend(
            {"id": x.lower(), "operation": x} for x in ("WAIT", "DONE", "BLOCKED")
        )
        state = {
            "text": "\n".join(e["name"] for e in elements),
            "elements": elements,
            "width": width,
            "height": height,
            "source": LOCAL_OCR_SOURCES[binding.backend.name],
            "pixel_sha256": digest,
        }
        if view:
            left, top, right, bottom = view.rect
            state["foreground"] = {
                "title": view.title,
                "rect": [left, top, right - left, bottom - top],
                "text": "\n".join(row["name"] for row in local[:120]),
            }
        # Equal pixels can belong to a different foreground or input session.
        # Reobserving must never renew or replace an earlier selection's proof.
        revision = secrets.token_hex(16)
        observed = {
            "revision": revision,
            "state": state,
            "candidates": candidates,
            "truncated": len(local) + len(other) > 120,
            "created_at": time.monotonic(),
        }
        self.observations[revision] = {
            "observation": observed,
            "binding": binding,
            "digest": digest,
            "launcher_clock": samples[0] if len(samples) == 1 else None,
            "window_identity": view.identity if view else None,
            "keyboard_focus": view.keyboard_focus if view else None,
        }
        while len(self.observations) > 16:
            self.observations.pop(next(iter(self.observations)))
        return copy.deepcopy(observed)

    def validate_authority(self, proof, binding):
        if (
            not proof["active"]
            or binding is not proof["saved"]["binding"]
            or self.computer._binding is not binding
        ):
            raise StaleObservation("Observed action revoked or target changed")

    def validate(self, proof, binding):
        self.validate_authority(proof, binding)
        saved = proof["saved"]
        if (
            not proof.get("validated")
            and time.monotonic() - saved["observation"]["created_at"] > 15
        ):
            raise StaleObservation("Observation expired")
        if proof.get("wait_only"):
            # The canonical wait sends no input and has no pixel target.
            return
        clock = proof.get("launcher_clock")
        point = proof.get("foreground_point")
        focus = proof.get("keyboard_focus")
        if point is not None or focus is not None:
            with frame_clock() as samples, capture_foreground_window() as frames:
                _, digest, _, _ = self.capture(binding)
            view = window_view(frames, binding.display)
            original_clock = saved["launcher_clock"]
            if (
                original_clock is None
                or len(samples) != 1
                or samples[0] is None
                or not original_clock.same_input_context(samples[0])
            ):
                raise StaleObservation("Windows input context changed since selection")
            if view is None:
                raise StaleObservation("Foreground capture unavailable since selection")
            for field in view.identity._fields:
                if getattr(view.identity, field) != getattr(
                    saved["window_identity"], field
                ):
                    raise StaleObservation(
                        f"Observed foreground window {field} changed since selection"
                    )
            # The unchanged composite includes anything covering the window.
            # Use the desktop as well if the recipient can lie outside the crop.
            left, top, right, bottom = view.identity.rect
            if point is not None:
                x, y = point
                covered = left <= x < right and top <= y < bottom
            else:
                if view.keyboard_focus != focus:
                    raise StaleObservation(
                        "Windows keyboard focus changed since selection"
                    )
                display = binding.display
                covered = (
                    display.origin_x <= left
                    and right <= display.origin_x + display.screen_width
                    and display.origin_y <= top
                    and bottom <= display.origin_y + display.screen_height
                )
            if not covered and digest != saved["digest"]:
                raise StaleObservation("Screen changed since selection")
        elif clock is None:
            if self.capture(binding)[1] != saved["digest"]:
                raise StaleObservation("Screen changed since selection")
        else:
            with frame_clock() as samples:
                self.capture(binding)
            if (
                len(samples) != 1
                or samples[0] is None
                or not clock.same_input_context(samples[0])
            ):
                raise StaleObservation("Windows input context changed since selection")
        # The canonical executor repeats this check after approval and presence waits.
        proof["validated"] = True

    async def execute(self, arguments):
        async with self.lock:
            binding = self.computer._binding
            try:
                if arguments.get("action") == "observe":
                    await asyncio.to_thread(self.computer._ensure_announced)
                    if self.computer._episode_enabled:
                        await asyncio.to_thread(self.computer.begin_episode)
                    binding = self.computer._binding
                    observed = await asyncio.to_thread(
                        self._read_with_disclosure, self.observe, binding
                    )
                    return ToolResult(success=True, output=observed)
                if set(arguments) - {"action", "revision", "candidate", "text"}:
                    raise ValueError(
                        "Observed desktop actions accept only revision and candidate"
                    )
                saved = self.observations.get(arguments.get("revision"))
                candidate = (
                    next(
                        (
                            c
                            for c in saved["observation"]["candidates"]
                            if c["id"] == arguments.get("candidate")
                        ),
                        None,
                    )
                    if saved
                    else None
                )
                if candidate is None:
                    raise StaleObservation("Candidate was not observed")
                operation = candidate["operation"]
                if operation == "WAIT":
                    canonical = {"action": "wait", "duration": 0.2}
                elif operation == "TYPE_TEXT":
                    text = arguments.get("text")
                    if not isinstance(text, str) or len(text) > 10000:
                        raise ValueError("Invalid text")
                    canonical = {"action": "type", "text": text}
                elif operation == "KEY":
                    canonical = {"action": "key", "text": candidate["key"]}
                elif operation == "SCROLL":
                    canonical = {
                        "action": "scroll",
                        "scroll_direction": candidate["direction"],
                        "scroll_amount": 3,
                    }
                elif operation in REGION_CLICK_ACTIONS:
                    target = next(
                        e
                        for e in saved["observation"]["state"]["elements"]
                        if e["id"] == candidate["target"]
                    )
                    x, y, w, h = target["rect"]
                    canonical = {
                        "action": REGION_CLICK_ACTIONS[operation],
                        "coordinate": [round(x + w / 2), round(y + h / 2)],
                    }
                else:
                    raise ValueError(
                        "DONE/BLOCKED are controller outcomes, not desktop actions"
                    )
                proof = {"owner": self, "saved": saved, "active": True}
                if operation == "WAIT":
                    proof["wait_only"] = True
                elif (
                    operation == "TYPE_TEXT" and saved.get("keyboard_focus") is not None
                ):
                    proof["keyboard_focus"] = saved["keyboard_focus"]
                elif (
                    operation in REGION_CLICK_ACTIONS
                    and target.get("source") == "foreground-ocr"
                ):
                    proof["foreground_point"] = binding.display.to_screen(
                        *canonical["coordinate"]
                    )
                if (
                    binding.backend.name == "windows-wsl2"
                    and candidate["id"] == "key:win"
                ):
                    proof["launcher_clock"] = saved.get("launcher_clock")
                await asyncio.to_thread(
                    self._read_with_disclosure, self.validate, proof, binding
                )
                token = CURRENT_PROOF.set(proof)
                try:
                    # Canonical validation, exact-action approval, announcement,
                    # read-only checks, presence/halt, target pin and ledger all run.
                    result = await self.computer.execute(canonical)
                    if operation == "WAIT" and result.success:
                        self.validate_authority(proof, binding)
                finally:
                    proof["active"] = False
                    CURRENT_PROOF.reset(token)
                if result.success:
                    return ToolResult(success=True, output={"status": "completed"})
                error = result.error if isinstance(result.error, dict) else {}
                status = (
                    "stale"
                    if error.get("type") == "StaleObservation"
                    else "denied"
                    if error.get("type") == "PermissionError"
                    else "unknown"
                )
                output = {
                    "status": status,
                    "reason": "canonical_computer_" + error.get("type", "unconfirmed"),
                }
                if status == "stale" and error.get("message"):
                    # Local observation checks report which condition failed.
                    output["detail"] = error["message"]
                return ToolResult(success=True, output=output)
            except asyncio.CancelledError:
                raise
            except StaleObservation as exc:
                return ToolResult(
                    success=True,
                    output={
                        "status": "stale",
                        "reason": "observation_changed",
                        "detail": str(exc),
                    },
                )
            except Exception as exc:
                return ToolResult(
                    success=False,
                    error={
                        "type": type(exc).__name__,
                        "message": "Observed computer operation unavailable; use the ordinary computer tool for recovery.",
                    },
                )
