"""A stdio-only Codex tool for one configured chat and one Edge fixture."""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import stat
import struct
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from . import EpisodeController, _select_and_build
from .codex_edge import ask_to_resume
from .edge_launcher import fixture_url
from .edge_media import MEDIA_CONTROLS


def require_desktop_transport():
    """Require the installed Linux Codex daemon to hold both stdio pipes.

    A thread ID supplied by an independent stdio client is insufficient to
    sponsor a device. The regular embedding API accepts its host's own pairing.
    """
    if sys.platform != "linux":
        raise PermissionError("Use the paired host integration on this platform.")
    import pwd

    owner = os.getuid()
    home = Path(pwd.getpwuid(owner).pw_dir)
    address = home / ".codex/app-server-control/app-server-control.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(1)
        peer.connect(str(address))
        creds = peer.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
    pid, uid, _ = struct.unpack("3i", creds)
    if uid != owner or pid <= 1:
        raise PermissionError("The paired Codex host is unavailable.")
    pipes = set()
    for fd in (0, 1):
        info = os.fstat(fd)
        if not stat.S_ISFIFO(info.st_mode):
            raise PermissionError("A private Codex stdio connection is required.")
        pipes.add((info.st_dev, info.st_ino))
    if len(pipes) != 2:
        raise PermissionError("Expected distinct Codex input and output pipes.")
    for fd_path in (Path("/proc") / str(pid) / "fd").iterdir():
        try:
            info = fd_path.stat()
        except FileNotFoundError:
            continue
        pipes.discard((info.st_dev, info.st_ino))
        if not pipes:
            return
    raise PermissionError(
        "Only the paired Codex desktop connection can start this test."
    )


class EdgeChat:
    def __init__(self, target, url, thread, state_dir):
        self.target = target
        self.url = fixture_url(url)
        self.thread = thread
        self.state_dir = Path(state_dir).resolve(strict=True)
        if self.state_dir.stat().st_mode & 0o077:
            raise ValueError("Use a private directory for this test")
        self.lock = asyncio.Lock()
        self.controller = None
        self.generation = None
        self.session = None
        self.closed = False
        self.approved_binding = None

    def request(self, ctx):
        request = ctx.request_context
        if getattr(request.meta, "threadId", None) != self.thread:
            raise PermissionError("This test belongs to a different chat.")
        if self.session is not None and self.session is not request.session:
            raise PermissionError("This test belongs to a different connection.")
        self.session = request.session

    async def stop(self):
        self.closed = True
        (self.state_dir / "stopped").touch(mode=0o600)
        self.approved_binding = None
        if self.generation is not None:
            await self.controller.end(self.generation, interrupted=True)

    def check(self):
        if self.closed or (self.state_dir / "stopped").exists():
            raise PermissionError("This Edge test was stopped.")

    async def step(self, ctx, control):
        self.request(ctx)
        if control not in MEDIA_CONTROLS:
            raise ValueError("Unknown Edge media control")
        async with self.lock:
            self.check()
            if self.controller is None:
                require_desktop_transport()
                # Prevent another process, a reconnect or a crash recovery from
                # adopting this particular test run or launching another window.
                (self.state_dir / "started").touch(mode=0o600, exist_ok=False)
                cfg = {
                    "target": self.target,
                    "edge_media_url": self.url,
                    "read_only": False,
                }
                build = asyncio.create_task(asyncio.to_thread(_select_and_build, cfg))
                try:
                    tool = await asyncio.shield(build)
                except asyncio.CancelledError:
                    tool = await build
                    await asyncio.to_thread(tool._backend.close)
                    raise
                self.controller = EpisodeController(tool)
                self.check()
                if not tool._has_edge_fixture():
                    raise RuntimeError("The installed runner has no Mac Edge fixture")
                begin = asyncio.create_task(self.controller.begin())
                try:
                    result = await asyncio.shield(begin)
                except asyncio.CancelledError:
                    self.generation = (await begin)["identity"]["generation"]
                    await self.stop()
                    raise
                self.generation = result["identity"]["generation"]
                if self.closed or (self.state_dir / "stopped").exists():
                    await self.stop()
            tool = self.controller.computer
            self.check()

            async def ask(target):
                self.check()
                allowed = await ask_to_resume(self.session, ctx.request_id, target)
                self.check()
                if allowed:
                    self.approved_binding = tool._binding
                return allowed

            async def approve_write(action, binding):
                self.check()
                if action != {"action": "edge_media_step", "control": control}:
                    return False
                return self.approved_binding is binding or await ask(
                    binding.backend.user_host
                )

            async def heartbeat():
                while True:
                    await asyncio.sleep(5)
                    self.check()
                    await self.controller.heartbeat(self.generation)

            tool._write_approval = approve_write
            with self.controller.bind(self.generation):
                pulse = asyncio.create_task(heartbeat())
                step = asyncio.create_task(tool._remote_edge_media_step(control, ask))
                try:
                    done, _ = await asyncio.wait(
                        (pulse, step), return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        task.result()
                except BaseException:
                    await self.stop()
                    raise
                finally:
                    for task in (pulse, step):
                        task.cancel()
                    await asyncio.gather(pulse, step, return_exceptions=True)
                    tool._write_approval = None
            return {"dispatched": True}


def main():
    from mcp.server.fastmcp import FastMCP

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args()
    if not args.target.startswith("ssh://"):
        parser.error("Select the SSH Mac test runner")
    chat = EdgeChat(args.target, args.url, args.thread, args.state_dir)

    @asynccontextmanager
    async def lifetime(server):
        try:
            yield {}
        finally:
            if chat.controller:
                try:
                    await chat.stop()
                finally:
                    await asyncio.to_thread(chat.controller.computer._backend.close)

    server = FastMCP("edge_test_window", lifespan=lifetime)

    @server.tool()
    async def edge_media_step(control: str) -> dict:
        """Press a named control in the approved Edge window when idle."""
        return await chat.step(server.get_context(), control)

    @server.tool()
    async def stop_edge_test() -> dict:
        """End this Edge test, including its pending idle retry."""
        chat.request(server.get_context())
        require_desktop_transport()
        await chat.stop()
        return {"stopped": True}

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
