"""Start a disposable Edge window without activating it on the user's desktop."""

from __future__ import annotations

import logging
import math
import os
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .edge_media import DocumentNotReady, FixtureUnavailable, MacEdgeFixture


def fixture_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme not in {"https", "http"}
        or parts.hostname not in {"localhost", "127.0.0.1", "::1"}
        or parts.username is not None
        or parts.password is not None
        or any(ord(char) < 32 for char in value)
    ):
        raise ValueError("the Edge fixture needs a loopback HTTP URL")
    return value


class EdgeApplication:
    """Hold the application instance returned by Launch Services for this launch."""

    def __init__(self, profile, url):
        from AppKit import (
            NSWorkspace,
            NSWorkspaceLaunchConfigurationArguments,
            NSWorkspaceLaunchNewInstance,
            NSWorkspaceLaunchWithoutActivation,
        )

        workspace = NSWorkspace.sharedWorkspace()
        executable = workspace.URLForApplicationWithBundleIdentifier_(
            "com.microsoft.edgemac"
        )
        existing = {app.processIdentifier() for app in workspace.runningApplications()}
        if executable is None:
            raise FixtureUnavailable("Microsoft Edge is unavailable")
        self.args = [
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--force-renderer-accessibility",
            url,
            "data:text/html,<title>Edge%20media%20companion</title>",
        ]
        self.app, error = workspace.launchApplicationAtURL_options_configuration_error_(
            executable,
            NSWorkspaceLaunchNewInstance | NSWorkspaceLaunchWithoutActivation,
            {NSWorkspaceLaunchConfigurationArguments: self.args},
            None,
        )
        if error or self.app is None:
            raise FixtureUnavailable(f"Edge launch failed: {error}")
        self.pid = self.app.processIdentifier()
        if (
            self.pid in existing
            or self.app.bundleIdentifier() != "com.microsoft.edgemac"
        ):
            raise FixtureUnavailable("Edge did not return a dedicated instance")

    def poll(self):
        return 0 if self.app.isTerminated() else None


class EdgeLauncher:
    """A single launch per remote worker. Startup and polling send no test input."""

    def __init__(self, url, backend):
        self.url = fixture_url(url)
        self.backend = backend
        self.profile = None
        self.process = None
        self.window = None
        self.fixture = None
        self.owned_browser = False
        self.startup_deadline = None

    def __call__(self):
        from . import macos_accessibility as ax

        self.backend._ensure_not_locked()
        idle = self.backend.presence_idle_ms()
        if not math.isfinite(idle) or idle < 0:
            raise FixtureUnavailable("Mac input activity is unavailable")
        if idle < 5000:
            self.startup_deadline = None
            return None
        if self.fixture is None:
            if self.startup_deadline is None:
                self.startup_deadline = time.monotonic() + 60
            elif time.monotonic() >= self.startup_deadline:
                raise FixtureUnavailable(
                    "Edge did not open the test document within one idle minute"
                )
        if self.process is None:
            if self.profile is not None:
                raise FixtureUnavailable("the previous Edge launch was interrupted")
            self.profile = tempfile.mkdtemp(prefix="amplifier-edge-media-")
            self.process = EdgeApplication(self.profile, self.url)
        if self.process.poll() is not None:
            raise FixtureUnavailable("the original Edge instance exited")
        # Chromium holds a symlink ending in the browser PID in its profile.
        # Require both the Launch Services instance and its private profile.
        if not self.owns_profile():
            if self.owned_browser:
                raise FixtureUnavailable(
                    "the original Edge profile is no longer in use"
                )
            return None
        self.owned_browser = True
        root = ax.AXUIElementCreateApplication(self.process.pid)
        error, windows = ax.AXUIElementCopyAttributeValue(root, "AXWindows", None)
        if error or not windows:
            if self.window is not None:
                raise FixtureUnavailable("the original Edge window disappeared")
            return None
        if len(windows) != 1 or (self.window is not None and windows[0] != self.window):
            raise FixtureUnavailable("the original Edge window changed")
        self.window = windows[0]
        # Wait for the local document in this exact window. A different URL or
        # a partially loaded accessibility tree cannot receive a media action.
        try:
            if self.fixture is None:
                self.fixture = MacEdgeFixture(
                    self.process,
                    self.profile,
                    self.url,
                    self.backend,
                    expected_window=self.window,
                )
        except DocumentNotReady:
            return None
        if not self.fixture.foreground():
            return None
        return {
            "process": self.process,
            "profile": self.profile,
            "url": self.url,
            "check_binding": self.check,
            "window": self.fixture,
            "companion_tab_title": "Edge media companion",
        }

    def owns_profile(self):
        try:
            owner = os.readlink(Path(self.profile) / "SingletonLock")
        except OSError:
            return False
        return owner.rpartition("-")[2] == str(self.process.pid)

    def check(self):
        if (
            self.process is None
            or self.process.poll() is not None
            or not self.owns_profile()
        ):
            raise FixtureUnavailable("the original Edge instance exited")

    def close(self):
        if self.process is not None and self.process.poll() is None:
            if not self.owns_profile():
                logging.getLogger(__name__).warning(
                    "Edge profile ownership unconfirmed; retaining %s", self.profile
                )
                return
            self.process.app.terminate()
            deadline = time.monotonic() + 3
            while self.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if self.process.poll() is None:
                logging.getLogger(__name__).warning(
                    "Edge is still exiting; retaining %s", self.profile
                )
                return
        if self.profile is not None:
            shutil.rmtree(Path(self.profile))
            self.profile = None
