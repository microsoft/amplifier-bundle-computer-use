"""Idle retry for a previously admitted, window-addressed Edge media fixture.

The launcher retains the original browser process and accessibility objects.
Nothing here launches or activates a browser, posts a key, or holds a button.
"""

from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


class FixtureUnavailable(RuntimeError):
    """The check cannot proceed on this binding. Acquire no replacement."""


class FixtureBusy(Exception):
    """A focus change prevented dispatch. Retry after the original tab is idle."""


class DocumentNotReady(FixtureUnavailable):
    """The original window has not exposed the test document yet."""


class UncertainDelivery(FixtureUnavailable):
    """An action may have landed. Inspect the media before another attempt."""


class EdgeMediaRun:
    """One fixture, guard and sponsored episode generation for the whole run."""

    def __init__(self, episode, identity, check_binding, fixture, *, quiet_seconds=5.0):
        if not math.isfinite(quiet_seconds) or quiet_seconds <= 0:
            raise ValueError("quiet_seconds must be positive and finite")
        if not episode.status(identity)["admission_open"]:
            raise FixtureUnavailable("a live guarded episode is required")
        self._episode = episode
        self._identity = dict(identity)
        self._check_binding = check_binding
        self._fixture = fixture
        self._quiet = quiet_seconds
        self._lock = threading.Lock()
        self._retired = False
        self._quiet_since = None

    def press(self, control, *, timeout=60.0):
        """Press once, waiting through confirmed non-delivery only."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        with self._lock, self._episode.admit(self._identity, controlling=True) as stop:
            if self._retired:
                raise FixtureUnavailable("this fixture binding is retired")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self._attempt(control, stop, deadline):
                    return
                stop.wait(min(0.05, max(0, deadline - time.monotonic())))
            raise TimeoutError("Edge did not become ready within the wait")

    def try_press(self, control):
        """A false result proves that this request dispatched no input."""
        with self._lock, self._episode.admit(self._identity, controlling=True) as stop:
            return self._attempt(control, stop, math.inf)

    def _attempt(self, control, stop, deadline):
        if self._retired:
            raise FixtureUnavailable("this fixture binding is retired")
        try:
            self._check(stop)
            focused = self._fixture.foreground()
            idle = self._fixture.idle_seconds()
            if not math.isfinite(idle) or idle < 0:
                raise FixtureUnavailable("Mac input activity is unavailable")
            now = time.monotonic()
            if not focused:
                self._quiet_since = None
                return False
            if self._quiet_since is None:
                # Age on the first sample proves prior input quiet, not focus.
                self._quiet_since = now
            if min(idle, now - self._quiet_since) < self._quiet:
                return False
            recipient = self._fixture.locate(control)
            if not self._fixture.foreground():
                self._quiet_since = None
                return False
            idle = self._fixture.idle_seconds()
            if not math.isfinite(idle) or idle < 0:
                raise FixtureUnavailable("Mac input activity is unavailable")
            self._check(stop)
            if idle < self._quiet or time.monotonic() >= deadline:
                self._quiet_since = None
                return False
            self._fixture.press(recipient)
            self._quiet_since = None
            return True
        except FixtureBusy:
            self._quiet_since = None
            return False
        except Exception:
            self._retired = True
            raise

    def _check(self, stop):
        self._check_binding()
        if stop.is_set() or not self._episode.status(self._identity)["admission_open"]:
            raise FixtureUnavailable("the fixture episode stopped")


class MacEdgeFixture:
    """Use an AX element from the original fixture document as the recipient."""

    _controls = {
        "fullscreen": (
            "AXButton",
            {"enter full screen", "enter fullscreen", "full screen"},
            "AXPress",
        ),
        "exit_fullscreen": (
            "AXButton",
            {"exit full screen", "exit fullscreen"},
            "AXPress",
        ),
        "mute": ("AXButton", {"mute"}, "AXPress"),
        "unmute": ("AXButton", {"unmute"}, "AXPress"),
        "play": ("AXButton", {"play"}, "AXPress"),
        "pause": ("AXButton", {"pause"}, "AXPress"),
        "volume_up": ("AXSlider", {"volume"}, "AXIncrement"),
        "volume_down": ("AXSlider", {"volume"}, "AXDecrement"),
    }

    def __init__(self, process, profile, url, backend, *, expected_window=None):
        from AppKit import NSRunningApplication

        from . import macos_accessibility as ax

        # Require the Popen for the dedicated Edge launched by the fixture.
        # The launcher owns this temporary profile and the local URL.
        args = process.args
        if (
            process.poll() is not None
            or not isinstance(args, (list, tuple))
            or not Path(profile).is_absolute()
            or [a for a in args if a.startswith("--user-data-dir=")]
            != [f"--user-data-dir={profile}"]
            or urlsplit(url).scheme not in {"http", "https"}
            or urlsplit(url).hostname not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise FixtureUnavailable(
                "expected a dedicated Edge process and local fixture"
            )
        self._app = NSRunningApplication.runningApplicationWithProcessIdentifier_(
            process.pid
        )
        if self._app is None or self._app.bundleIdentifier() != "com.microsoft.edgemac":
            raise FixtureUnavailable("the fixture process is not Microsoft Edge")
        self._process = process
        self._backend = backend
        self._ax = ax
        self._root = ax.AXUIElementCreateApplication(process.pid)
        self._url = url
        windows = self._attr(self._root, "AXWindows") or []
        if len(windows) != 1:
            raise FixtureUnavailable("expected one initial fixture window")
        self._window = windows[0]
        if expected_window is not None and self._window != expected_window:
            raise FixtureUnavailable("the original Edge window changed")
        documents = [
            node
            for node in self._walk(self._window)
            if self._attr(node, "AXRole") == "AXWebArea"
            and self._document_url(node) == url
        ]
        if len(documents) > 1:
            raise FixtureUnavailable("ambiguous fixture documents")
        if not documents:
            raise DocumentNotReady("could not identify the original fixture document")
        self._document = documents[0]

        self._tabs = None

    def bind_companion_tab(self, title):
        """Pin both tabs in the launcher-owned window before the visibility test."""
        if self._tabs is not None or not title or not self.foreground():
            raise FixtureUnavailable("cannot enroll the companion tab")
        groups = [
            node
            for node in self._walk(self._window)
            if self._attr(node, "AXRole") == "AXTabGroup"
        ]
        if len(groups) != 1:
            raise FixtureUnavailable("could not identify the fixture tab group")
        group = groups[0]
        members = self._attr(group, "AXTabs") or []
        if len(members) != 2:
            raise FixtureUnavailable("expected exactly the two fixture tabs")
        selected = self._attr(group, "AXValue")
        original = [
            tab for tab in members if tab == selected or self._attr(tab, "AXValue") == 1
        ]
        companion = [tab for tab in members if self._attr(tab, "AXTitle") == title]
        if len(original) != 1 or len(companion) != 1 or original[0] == companion[0]:
            raise FixtureUnavailable("could not distinguish the fixture tabs")
        self._tabs = (group, original[0], companion[0])

    def _attr(self, node, key):
        error, value = self._ax.AXUIElementCopyAttributeValue(node, key, None)
        return value if error == 0 else None

    def _document_url(self, node):
        value = self._attr(node, "AXURL")
        return (
            str(value.absoluteString()) if hasattr(value, "absoluteString") else value
        )

    def _walk(self, root):
        pending = [root]
        for _ in range(2048):
            if not pending:
                return
            node = pending.pop()
            yield node
            pending.extend(self._attr(node, "AXChildren") or [])
        if pending:
            raise FixtureUnavailable("fixture accessibility tree exceeds search limit")

    def idle_seconds(self):
        self._backend._ensure_not_locked()
        return self._backend.presence_idle_ms() / 1000

    def foreground(self):
        if self._process.poll() is not None or self._window not in (
            self._attr(self._root, "AXWindows") or []
        ):
            raise FixtureUnavailable("original fixture window or document is gone")
        companion_selected = False
        if self._tabs is not None:
            group, original, companion = self._tabs
            members = self._attr(group, "AXTabs") or []
            if (
                self._attr(group, "AXWindow") != self._window
                or original not in members
                or companion not in members
            ):
                raise FixtureUnavailable("one of the original fixture tabs is gone")
            selected = self._attr(group, "AXValue")
            if selected not in members:
                marked = [tab for tab in members if self._attr(tab, "AXValue") == 1]
                if len(marked) != 1:
                    return False
                selected = marked[0]
            if selected not in (original, companion):
                return False
            companion_selected = selected == companion
        if not companion_selected and (
            self._document_url(self._document) != self._url
            or self._attr(self._document, "AXWindow") != self._window
        ):
            raise FixtureUnavailable("the original fixture document is gone")
        return (
            self._app.isActive()
            and self._attr(self._root, "AXFocusedWindow") == self._window
        )

    def locate(self, control):
        if control in {"background_tab", "restore_tab"}:
            if self._tabs is None:
                raise FixtureUnavailable(
                    "the launcher has not enrolled both fixture tabs"
                )
            _, original, companion = self._tabs
            element = companion if control == "background_tab" else original
            if self._attr(element, "AXWindow") != self._window:
                raise FixtureUnavailable("fixture tab left its original window")
            return self._recipient(element, "AXPress")
        if control in KEYBOARD_CONTROLS:
            keyboard = getattr(self._process, "keyboard", None)
            if keyboard is None:
                raise FixtureUnavailable("The test window has no keyboard connection")
            if not self.foreground():
                raise FixtureBusy("The test window lost focus")
            keyboard.prepare(control)
            return keyboard, control
        spec = self._controls.get(control)
        if spec is None:
            raise FixtureUnavailable("no window-addressed action for this control")
        if (
            self._document_url(self._document) != self._url
            or self._attr(self._document, "AXWindow") != self._window
        ):
            raise FixtureUnavailable("the fixture document is unavailable")
        role, names, action = spec
        matches = []
        for node in self._walk(self._document):
            if self._attr(node, "AXRole") == role and any(
                str(self._attr(node, key) or "").strip().casefold() in names
                for key in ("AXTitle", "AXDescription")
            ):
                matches.append(node)
        if len(matches) != 1 or self._attr(matches[0], "AXWindow") != self._window:
            raise FixtureUnavailable("media control is absent or ambiguous")
        return self._recipient(matches[0], action)

    def _recipient(self, element, action):
        error, actions = self._ax.AXUIElementCopyActionNames(element, None)
        if error or action not in (actions or []):
            raise FixtureUnavailable("Edge does not expose this accessibility action")
        return element, action

    def press(self, recipient):
        # No focus restoration, coordinates, keyboard emulation or PID-based
        # input. AXPress addresses this element even when OS focus changes.
        element, action = recipient
        if action in KEYBOARD_CONTROLS:
            if element is not self._process.keyboard:
                raise FixtureUnavailable("The keyboard connection changed")
            element.press(action)
            return
        if self._ax.AXUIElementPerformAction(element, action) != 0:
            raise UncertainDelivery("Edge did not acknowledge the media control")


KEYBOARD_CONTROLS = frozenset({"zoom_in", "zoom_reset", "playback_key"})
MEDIA_CONTROLS = frozenset(
    (*MacEdgeFixture._controls, *KEYBOARD_CONTROLS, "background_tab", "restore_tab")
)
