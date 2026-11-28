"""Private pipe to the Edge process launched for a loopback media fixture."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import select
import signal
import time
from pathlib import Path
from urllib.parse import urlsplit

from .edge_media import FixtureBusy, FixtureUnavailable, UncertainDelivery


class EdgeKeyboard:
    def __init__(self, executable, profile, url):
        self.url = url
        self.pid = None
        self.exited = False
        self.session = None
        self.frame = None
        self.pending = None
        self.sequence = 0
        self.buffer = bytearray()
        parts = urlsplit(url)
        host = "[::1]" if parts.hostname == "::1" else parts.hostname
        # The extension only sets zoom scope. It cannot inject input or change
        # the zoom level. The browser's native Command+= shortcut does that.
        extension = Path(profile) / "zoom-scope"
        extension.mkdir(mode=0o700)
        (extension / "manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 3,
                    "version": "1",
                    "name": "Edge test tab zoom",
                    "host_permissions": [f"{parts.scheme}://{host}/*"],
                }
            )
        )
        (extension / "companion.html").write_text("<title>Edge media companion</title>")
        # Chromium derives an unpacked extension's ID from the canonical path.
        digest = hashlib.sha256(os.fsencode(extension.resolve())).hexdigest()[:32]
        ext_id = "".join(chr(ord("a") + int(n, 16)) for n in digest)
        self.companion_url = f"chrome-extension://{ext_id}/companion.html"
        self.args = [
            executable,
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--force-renderer-accessibility",
            "--remote-debugging-pipe",
            "--no-startup-window",
            f"--load-extension={extension}",
            f"--disable-extensions-except={extension}",
        ]
        read, self.writer = os.pipe()
        self.reader, write = os.pipe()
        try:
            # The child needs FDs 3 and 4. Duplicate sources above them before
            # spawning so file actions never overwrite either source.
            r = fcntl.fcntl(read, fcntl.F_DUPFD_CLOEXEC, 5)
            try:
                w = fcntl.fcntl(write, fcntl.F_DUPFD_CLOEXEC, 5)
                try:
                    self.pid = os.posix_spawn(
                        executable,
                        self.args,
                        os.environ,
                        file_actions=[
                            (os.POSIX_SPAWN_DUP2, r, 3),
                            (os.POSIX_SPAWN_DUP2, w, 4),
                            (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
                            (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
                            (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
                        ],
                    )
                finally:
                    os.close(w)
            finally:
                os.close(r)
        except BaseException:
            os.close(self.reader)
            os.close(self.writer)
            raise
        finally:
            os.close(read)
            os.close(write)
        try:
            # Bind by returned Chromium identity, never by searching for a
            # likely tab. Both initial targets belong to this empty profile.
            self.target = self._call(
                "Target.createTarget",
                {"url": url, "newWindow": True, "background": True},
                timeout=30,  # The first reply includes cold browser startup.
            )["targetId"]
            self.window = self._window()
            self.session = self._attach(self.target)
            companion = self._call(
                "Target.createTarget",
                {
                    "url": self.companion_url,
                    "background": True,
                    "newWindow": False,
                },
            )["targetId"]
            self.companion = self._attach(companion)
        except BaseException:
            self.close()
            raise

    def poll(self):
        if not self.exited:
            self.exited = os.waitpid(self.pid, os.WNOHANG)[0] == self.pid
        return 0 if self.exited else None

    def close(self):
        for name in ("writer", "reader"):
            fd = getattr(self, name)
            if fd is not None:
                setattr(self, name, None)
                os.close(fd)
        if self.pid is not None and self.poll() is None:
            # Unreaped child PID is ours even during shutdown.
            os.kill(self.pid, signal.SIGTERM)
            deadline = time.monotonic() + 3
            while self.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)

    def _call(self, method, params=None, session=None, *, timeout=5):
        self.sequence += 1
        req = {"id": self.sequence, "method": method, "params": params or {}}
        if session:
            req["sessionId"] = session
        message = json.dumps(req).encode() + b"\x00"
        if os.write(self.writer, message) != len(message):
            raise FixtureUnavailable("Edge pipe closed during a request")
        deadline = time.monotonic() + timeout
        while True:
            i = self.buffer.find(0)
            if i >= 0:
                data = json.loads(self.buffer[:i])
                del self.buffer[: i + 1]
                if data.get("id") != self.sequence:
                    continue
                if "error" in data:
                    raise FixtureUnavailable(
                        f"Edge rejected {method}: {data['error'].get('message')}"
                    )
                return data["result"]
            if not select.select(
                [self.reader], [], [], max(0, deadline - time.monotonic())
            )[0]:
                raise FixtureUnavailable(f"Edge timed out during {method}")
            chunk = os.read(self.reader, 65536)
            if not chunk or len(self.buffer) + len(chunk) > 1024 * 1024:
                raise FixtureUnavailable(
                    "Edge closed the test connection or exceeded its message limit"
                )
            self.buffer.extend(chunk)

    def _window(self):
        return self._call("Browser.getWindowForTarget", {"targetId": self.target})[
            "windowId"
        ]

    def _attach(self, target):
        return self._call(
            "Target.attachToTarget", {"targetId": target, "flatten": True}
        )["sessionId"]

    def prepare(self, control):
        self.pending = None
        frame = self._call("Page.getFrameTree", session=self.session)["frameTree"][
            "frame"
        ]
        if self.frame is None:
            self.frame = (frame["id"], frame["loaderId"])
        if (
            self.frame != (frame["id"], frame["loaderId"])
            or frame["url"] != self.url
            or self._window() != self.window
        ):
            raise FixtureUnavailable("Original Edge tab moved or navigated")
        if control in ("zoom_in", "zoom_reset"):
            expr = (
                "(async()=>{if(location.href!=="
                + json.dumps(self.companion_url)
                + ")return false; const tabs=(await chrome.tabs.query({})).filter(t=>t.url==="
                + json.dumps(self.url)
                + ");if(tabs.length!==1)return false; const id=tabs[0].id;"
                "if((await chrome.tabs.getZoomSettings(id)).scope!=='per-tab')"
                "await chrome.tabs.setZoomSettings(id,{mode:'automatic',scope:'per-tab'});"
                "return (await chrome.tabs.getZoomSettings(id)).scope==='per-tab'})()"
            )
            scoped = self._call(
                "Runtime.evaluate",
                {"expression": expr, "awaitPromise": True, "returnByValue": True},
                self.companion,
            )
            if scoped["result"].get("value") is not True:
                raise FixtureUnavailable("Zoom would affect other tabs")
        focused = self._call(
            "Runtime.evaluate", {"expression": "document.hasFocus()"}, self.session
        )
        if focused["result"].get("value") is not True:
            raise FixtureBusy("The test tab does not have keyboard focus")
        self.pending = control

    def press(self, control):
        if self.pending != control or control not in {
            "zoom_in",
            "zoom_reset",
            "playback_key",
        }:
            raise FixtureUnavailable("No matching prepared keyboard control")
        self.pending = None
        char, code, mac, win, mod = {
            "zoom_in": ("=", "Equal", 24, 187, 4),
            "zoom_reset": ("0", "Digit0", 29, 48, 4),
            "playback_key": (" ", "Space", 49, 32, 0),
        }[control]
        key = {
            "key": char,
            "code": code,
            "nativeVirtualKeyCode": mac,
            "windowsVirtualKeyCode": win,
            "modifiers": mod,
            "text": char,
            "unmodifiedText": char,
        }
        try:
            self._call(
                "Input.dispatchKeyEvent", {"type": "rawKeyDown", **key}, self.session
            )
            self._call("Input.dispatchKeyEvent", {"type": "keyUp", **key}, self.session)
        except Exception as exc:
            raise UncertainDelivery("Could not confirm the Edge shortcut") from exc
