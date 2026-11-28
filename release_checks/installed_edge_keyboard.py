"""Visible keyboard regression on a disposable macOS CI desktop."""

import importlib
import json
import os
import sys
import tempfile
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def main():
    assert os.environ.get("GITHUB_ACTIONS") == "true" and sys.platform == "darwin"
    # Load the exact standalone target payload as the SSH runner does.
    name = "amplifier_module_tool_computer_use"
    package = types.ModuleType(name)
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "modules/tool-computer-use" / name)
    ]
    sys.modules[name] = package
    keyboard = importlib.import_module(name + ".edge_keyboard").EdgeKeyboard

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<title>Edge keyboard</title><button autofocus>Play</button>"
            )

    def until(read, expected):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            value = read()
            if value == expected:
                return
            time.sleep(0.05)
        raise AssertionError((value, expected))

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Page) as server,
        tempfile.TemporaryDirectory() as profile,
    ):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/fixture"
        driver = keyboard(
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            profile,
            url,
        )
        try:

            def value(expr, session):
                return driver._call("Runtime.evaluate", {"expression": expr}, session)[
                    "result"
                ].get("value")

            def focus(target, session):
                driver._call("Target.activateTarget", {"targetId": target})
                until(lambda: value("document.hasFocus()", session), True)

            until(lambda: value("location.href", driver.session), url)
            until(
                lambda: value("document.title", driver.companion),
                "Edge media companion",
            )
            witness = driver._call(
                "Target.createTarget", {"url": url + "-witness", "newWindow": True}
            )["targetId"]
            other = driver._attach(witness)
            until(lambda: value("location.href", other), url + "-witness")
            focus(driver.target, driver.session)
            before = value("devicePixelRatio", driver.session)
            other_before = value("devicePixelRatio", other)
            for _ in range(5):
                driver.prepare("zoom_in")
                driver.press("zoom_in")
                time.sleep(0.15)
            until(lambda: value("devicePixelRatio", driver.session), 2 * before)
            assert value("devicePixelRatio", other) == other_before
            driver.prepare("zoom_reset")
            driver.press("zoom_reset")
            until(lambda: value("devicePixelRatio", driver.session), before)
            print(
                json.dumps({"nativeZoom": 200, "sameOriginWitness": 100, "reset": 100}),
                flush=True,
            )
        finally:
            driver.close()
            server.shutdown()


if __name__ == "__main__":
    main()
