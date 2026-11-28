"""Production lifecycle functions against inert backends, not native qualification."""

from __future__ import annotations

import asyncio
import io
import json
import queue
import threading
import time
from functools import wraps

import amplifier_module_tool_computer_use as cu
import pytest
from amplifier_core.testing import MockCoordinator
from amplifier_module_tool_computer_use.episode import (
    Episode,
    EpisodeError,
    new_episode_generation,
)
from amplifier_module_tool_computer_use.ledger import HeldInputLedger
from amplifier_module_tool_computer_use.remote_agent import RemoteAgent
from amplifier_module_tool_computer_use.remote_backend import RemoteBackend
from amplifier_module_tool_computer_use.ssh_transport import SshTransport
from amplifier_module_tool_computer_use.wire import Request, Response
from test_neutral_computer import Backend, batch
from test_remote_agent import _FakeBackend


class Indicator:
    def __init__(self):
        self.states = []
        self.healthy = True
        self.closed = False

    def start(self, state="viewing"):
        return self.update(state)

    def update(self, state):
        self.states.append(state)
        return self.status()

    def status(self):
        return {"available": True, "ready": True, "healthy": self.healthy}

    def close(self):
        self.closed = True
        return {
            "healthy": False,
            "closed": True,
            "surface_absent": True,
            "process_settled": True,
            "helper_exit": 0 if self.states[-1] == "released" else 2,
        }


def wait_for(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not observed"
        time.sleep(0.005)


def run_async(function):
    # A private loop leaves legacy sync tests' current loop untouched.
    @wraps(function)
    def run(*args, **kwargs):
        with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
            return runner.run(function(*args, **kwargs))

    return run


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setattr(cu, "SHOT_DIR", tmp_path)
    indicator = Indicator()
    tool = cu.ComputerTool(Backend(), {"_indicator_factory": lambda: indicator})
    tool._episode_enabled = True
    tool._announced = True
    tool.resolve_display()
    yield tool, indicator
    if tool._episode_identity is not None:
        tool.end_episode(interrupted=True)
    with cu._episode_registry_lock:
        cu._episode_registry.clear()


@run_async
async def test_capture_only_reasoning_gaps_batch_desktop_and_explicit_release(rig):
    tool, indicator = rig
    assert (await tool.execute({"action": "screenshot"})).success
    generation = tool.episode_status()["identity"]["generation"]
    assert indicator.states == ["viewing"]
    await asyncio.sleep(0.02)  # queue is empty, sponsor is still active
    assert tool.episode_status()["state"] == "viewing"
    assert not indicator.closed
    assert (
        await tool.execute(batch({"action": "key", "text": "A"}, capture=False))
    ).success
    assert "controlling" in indicator.states
    tool._backend.get_clipboard = lambda: "inert"
    assert (await cu.DesktopTool(tool).execute({"action": "get_clipboard"})).success
    result = await cu.DesktopTool(tool).execute(
        {"action": "end_episode", "generation": generation}
    )
    assert result.output["state"] == "released"
    assert result.output["release_confirmed"]
    assert indicator.closed and indicator.states[-1] == "released"
    assert not (await tool.execute({"action": "key", "text": "A"})).success


@pytest.mark.parametrize("action", ["get_clipboard", "set_clipboard", "focus_window"])
@run_async
async def test_cancelled_desktop_worker_not_released_and_queued_call_refused(
    rig, action
):
    tool, indicator = rig
    entered, proceed, settled = threading.Event(), threading.Event(), threading.Event()

    def blocked(*args):
        entered.set()
        assert proceed.wait(5)
        settled.set()
        return "inert"

    setattr(tool._backend, action, blocked)
    desktop = cu.DesktopTool(tool)
    task = asyncio.create_task(
        desktop.execute({"action": action, "text": "x", "handle": "1"})
    )
    assert await asyncio.to_thread(entered.wait, 2)
    generation = tool.episode_status()["identity"]["generation"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    controller = cu.EpisodeController(tool)
    status = controller.fence(generation)
    assert status["workers"] == 1 and not status["release_confirmed"]
    assert "released" not in indicator.states
    queued = await tool.execute({"action": "key", "text": "A"})
    assert not queued.success
    proceed.set()
    assert await asyncio.to_thread(settled.wait, 2)
    result = await controller.end(generation, interrupted=True)
    assert result["workers"] == 0 and result["state"] == "interrupted"
    assert "released" not in indicator.states


def test_failed_release_keeps_custody_and_never_issues_success_notification(rig):
    tool, indicator = rig
    notifications = []
    ledger = HeldInputLedger(
        deadman_seconds=100, on_release=lambda *args: notifications.append(args)
    )
    tool._ledger = ledger
    tool.begin_episode()

    def fail():
        raise RuntimeError("inert release failure")

    # Even legacy callers explicitly passing false must retain failed custody.
    ledger.hold("key", "owned", fail, retain_on_failure=False)
    assert ledger.release_all() == []
    assert ledger.held_tokens == ["owned"] and notifications == []
    first = tool.end_episode()
    second = tool.end_episode()
    assert first["state"] == second["state"] == "interrupted"
    assert not first["release_confirmed"] and not second["release_confirmed"]
    assert "released" not in indicator.states
    ledger.stop()


@run_async
async def test_second_owner_and_stale_scope_cannot_touch_new_generation(rig):
    tool, _ = rig
    controller = cu.EpisodeController(tool)
    first = await controller.begin()
    old = first["identity"]["generation"]
    sibling = cu.ComputerTool(tool._backend, {"_indicator_factory": Indicator})
    sibling._episode_enabled = True
    sibling._announced = True
    with pytest.raises(cu.BackendError, match="another controller"):
        sibling.begin_episode()
    with pytest.raises(cu.BackendError, match="stale"):
        tool.end_episode("not-the-owner")
    assert (await controller.end(old))["state"] == "released"
    second = await controller.begin()
    assert second["identity"]["generation"] != old
    with pytest.raises(cu.BackendError, match="stale"):
        controller.fence(old)
    # Existing descendant context cannot silently attach to a new sponsor.
    token = cu._episode_scope.set((tool, old))
    try:
        result = await tool.execute({"action": "key", "text": "A"})
        assert not result.success and "stale" in result.error["message"]
    finally:
        cu._episode_scope.reset(token)


@pytest.mark.parametrize("loss", ["expiry", "helper"])
def test_watchdog_fences_without_held_input_or_next_call(loss):
    indicator = Indicator()
    now = [1.0]
    episode = Episode(
        "target",
        lambda: indicator,
        lambda: True,
        clock=lambda: now[0],
        lease_seconds=0.1,
    )
    identity = {"owner": "owner", "target": "target", "generation": "generation"}
    episode.begin(identity)
    if loss == "expiry":
        now[0] = 2.0
    else:
        indicator.healthy = False
    wait_for(lambda: episode.status()["state"] == "interrupted")
    with pytest.raises(EpisodeError):
        episode.heartbeat(identity)
    with pytest.raises(EpisodeError), episode.admit(identity):
        pytest.fail("fenced episode admitted")
    assert "released" not in indicator.states


def test_remote_revocation_not_queued_behind_native_dispatch_and_no_replay():
    backend, indicator = _FakeBackend(), Indicator()
    agent = RemoteAgent(
        backend,
        read_only=False,
        require_episode=True,
        indicator_factory=lambda: indicator,
    )
    identity = {
        "owner": "owner",
        "target": agent._episode_target,
        "generation": new_episode_generation(),
    }
    assert agent._dispatch(Request(1, "episode_begin", {"identity": identity})).ok
    entered, proceed = threading.Event(), threading.Event()
    calls = []

    def blocked(combo):
        entered.set()
        assert proceed.wait(3)
        calls.append(combo)

    backend.key = blocked
    worker = threading.Thread(
        target=agent._dispatch,
        args=(Request(2, "key", {"combo": "A", "_episode": identity}),),
    )
    worker.start()
    assert entered.wait(2)
    # Exactly the reader-side production notice path, while dispatch is blocked.
    assert agent._episode_notice(Request(3, "episode_revoke", {"identity": identity}))
    assert not agent._dispatch(
        Request(4, "key", {"combo": "B", "_episode": identity})
    ).ok
    assert agent._episode.status()["workers"] == 1
    assert "released" not in indicator.states
    proceed.set()
    worker.join(2)
    end = agent._dispatch(Request(5, "episode_end", {"identity": identity}))
    assert end.ok and end.result["state"] == "released"
    assert calls == ["A"]  # no input retry after an unknown/lost reply


def test_remote_notify_uses_write_lock_not_response_lock():
    transport = SshTransport.__new__(SshTransport)
    transport._lock = threading.Lock()
    transport._write_lock = threading.Lock()

    class Process:
        stdin = io.BytesIO()

    transport._proc = Process()
    with transport._lock:
        transport.notify(Request(1, "episode_revoke", {"identity": {}}).encode())
    assert json.loads(transport._proc.stdin.getvalue())["op"] == "episode_revoke"


@run_async
async def test_production_mount_exports_trusted_controller_and_cleanup(
    rig, monkeypatch
):
    tool, _ = rig
    monkeypatch.setattr(cu, "_select_and_build", lambda cfg: tool)
    coordinator = MockCoordinator()
    mounted = await cu.mount(coordinator)
    controller = coordinator.get_capability("computer_use.episodes")
    status = await controller.begin()
    generation = status["identity"]["generation"]
    with controller.bind(generation):
        assert (await tool.execute({"action": "screenshot"})).success
    await mounted()
    assert not tool.episode_status()["admission_open"]
    assert coordinator.get_capability("computer_use.episodes") is None


@pytest.mark.parametrize("replacement", [False, True])
@run_async
async def test_late_remote_begin_reply_cannot_clear_host_fence_with_notice_delayed(
    replacement,
):
    tool, agent, target = remote_rig()
    if replacement:
        tool.begin_episode()
        assert tool.end_episode()["state"] == "released"
    backend = tool._backend
    transport = backend._transport
    send = transport.send
    target_ready, release_reply = threading.Event(), threading.Event()
    notices = []

    def delayed_send(line):
        response = send(line)
        if json.loads(line)["op"] == "episode_begin":
            target_ready.set()
            assert release_reply.wait(3)
        return response

    transport.send = delayed_send
    transport.notify = lambda line: notices.append(line)
    keys = []
    target.key = keys.append
    controller = cu.EpisodeController(tool)
    beginning = asyncio.create_task(controller.begin())
    assert await asyncio.to_thread(target_ready.wait, 2)
    generation = tool._episode_identity["generation"]
    assert agent._episode.status()["admission_open"]
    controller.fence(generation, interrupted=True)
    release_reply.set()
    with pytest.raises(cu.BackendError, match="fenced"):
        await beginning
    assert backend._episode_fenced
    assert controller.cached_status()["state"] == "interrupted"
    result = await tool.execute({"action": "key", "text": "A"})
    assert not result.success and keys == []
    for line in notices:
        agent._episode_notice(Request(**json.loads(line)))
    transport.notify = lambda line: agent._episode_notice(Request(**json.loads(line)))
    await controller.end(generation, interrupted=True)
    tool._ledger.stop()


def test_lost_begin_reply_reconciles_status_without_replaying_begin():
    backend = RemoteBackend()
    identity = {"owner": "owner", "target": "target", "generation": "generation"}
    calls = []

    def call(op, **kwargs):
        calls.append(op)
        if op == "episode_begin":
            raise cu.BackendError("lost reply")
        return {"identity": identity, "state": "viewing", "workers": 0}

    backend._call = call
    with pytest.raises(cu.BackendError):
        backend.begin_episode(identity)
    assert backend.episode_status(identity)["identity"] == identity
    assert calls == ["episode_begin", "episode_status"]


@pytest.mark.parametrize("loss", ["expiry", "helper"])
def test_end_and_cached_status_check_deadline_before_watchdog_tick(loss):
    indicator = Indicator()
    clock = [0.0]
    episode = Episode("t", lambda: indicator, lambda: True, clock=lambda: clock[0])
    identity = {"owner": "o", "target": "t", "generation": "g"}
    episode.begin(identity)
    if loss == "expiry":
        clock[0] = 10.01
    else:
        indicator.healthy = False
    result = episode.end(identity)
    assert result["state"] == "interrupted"
    assert "released" not in indicator.states
    assert not episode.status()["admission_open"]


def test_indicator_upgrade_exception_is_sticky():
    indicator = Indicator()
    update = indicator.update

    def fail(state):
        if state == "controlling":
            raise RuntimeError("unknown indicator acknowledgement")
        return update(state)

    indicator.update = fail
    episode = Episode("t", lambda: indicator, lambda: True)
    identity = {"owner": "o", "target": "t", "generation": "g"}
    episode.begin(identity)
    with pytest.raises(EpisodeError), episode.admit(identity, controlling=True):
        pytest.fail("admitted without indicator")
    indicator.update = update
    with pytest.raises(EpisodeError):
        episode.heartbeat(identity)
    assert episode.end(identity)["state"] == "interrupted"


@pytest.mark.parametrize("surface", ["computer", "desktop"])
@run_async
async def test_call_queued_at_band_cannot_attach_replacement_generation(
    rig, monkeypatch, surface
):
    tool, _ = rig
    entered, proceed = asyncio.Event(), asyncio.Event()
    acquire = tool._acquire_batch_band

    async def gate():
        entered.set()
        await proceed.wait()
        return await acquire()

    monkeypatch.setattr(tool, "_acquire_batch_band", gate)
    tool._backend.get_clipboard = lambda: "inert"
    target = tool if surface == "computer" else cu.DesktopTool(tool)
    payload = (
        {"action": "key", "text": "A"}
        if surface == "computer"
        else {"action": "get_clipboard"}
    )
    queued = asyncio.create_task(target.execute(payload))
    await asyncio.wait_for(entered.wait(), 2)
    old = tool.episode_status()["identity"]["generation"]
    assert (await asyncio.to_thread(tool.end_episode, old))["state"] == "released"
    tool.begin_episode(explicit=True)
    proceed.set()
    assert not (await queued).success
    assert tool._backend.calls == []


def test_reader_revoke_overtaking_queued_begin_remains_fenced():
    indicator = Indicator()
    agent = RemoteAgent(
        _FakeBackend(), require_episode=True, indicator_factory=lambda: indicator
    )
    identity = {
        "owner": "o",
        "target": agent._episode_target,
        "generation": new_episode_generation(),
    }
    lines = queue.Queue()
    entered, proceed, revoked = threading.Event(), threading.Event(), threading.Event()
    dispatch, notice = agent._dispatch, agent._episode_notice

    def gated(req):
        if req.op == "episode_begin":
            entered.set()
            assert proceed.wait(3)
        return dispatch(req)

    def observed(req):
        result = notice(req)
        if req.op == "episode_revoke":
            revoked.set()
        return result

    agent._dispatch, agent._episode_notice = gated, observed

    class Input:
        def __iter__(self):
            while (line := lines.get()) is not None:
                yield line

    stdout = io.StringIO()
    worker = threading.Thread(target=agent.run, args=(Input(), stdout))
    worker.start()
    lines.put(Request(1, "episode_begin", {"identity": identity}).encode())
    assert entered.wait(2)
    lines.put(Request(2, "episode_revoke", {"identity": identity}).encode())
    assert revoked.wait(2)
    lines.put(Request(3, "key", {"combo": "A", "_episode": identity}).encode())
    proceed.set()
    lines.put(Request(4, "bye").encode())
    lines.put(None)
    worker.join(3)
    assert not worker.is_alive()
    replies = {
        row["id"]: row for row in map(json.loads, stdout.getvalue().splitlines())
    }
    assert replies[1]["ok"] is False and replies[3]["ok"] is False
    assert 2 not in replies  # one-way notice never disturbs response framing


def remote_rig():
    target = _FakeBackend()
    agent = RemoteAgent(
        target, read_only=False, require_episode=True, indicator_factory=Indicator
    )

    class Transport:
        user_host = "inert"
        port = None

        def close(self):
            pass

        def send(self, line):
            req = json.loads(line)
            return agent._dispatch(Request(**req)).encode()

        def notify(self, line):
            agent._episode_notice(Request(**json.loads(line)))

    backend = RemoteBackend({"_transport": Transport()})
    backend._transport.agent = agent
    backend._connected = True
    backend.handshake = {"episode_target": agent._episode_target}
    tool = cu.ComputerTool(backend, {"read_only": False, "gate_writes": False})
    tool._episode_enabled = True
    tool._announced = True
    tool.resolve_display()
    tool._ledger = HeldInputLedger(deadman_seconds=100)
    return tool, agent, target


@run_async
async def test_remote_target_release_reconciles_controller_without_replaying_up():
    tool, agent, target = remote_rig()
    assert (
        await tool.execute({"action": "left_mouse_down", "coordinate": [1, 1]})
    ).success
    assert tool._mouse_pending
    result = await asyncio.to_thread(tool.end_episode)
    assert result["state"] == "released"
    assert not tool._mouse_pending and tool._ledger.held_tokens == []
    assert not agent._ledger.held_tokens and len(target.mouse_ups) == 1
    tool._ledger.release_all()
    assert len(target.mouse_ups) == 1
    tool._ledger.stop()


def test_public_end_fences_before_waiting_sponsor_status_lock():
    tool, agent, _ = remote_rig()
    tool.begin_episode()
    entered, proceed, ending = threading.Event(), threading.Event(), threading.Event()
    status = tool._episode.episode_status

    def blocked(identity):
        entered.set()
        assert proceed.wait(3)
        return status(identity)

    tool._episode.episode_status = blocked
    begin_worker = threading.Thread(target=lambda: _ignore_error(tool.begin_episode))
    begin_worker.start()
    assert entered.wait(2)

    def end():
        ending.set()
        tool.end_episode()

    end_worker = threading.Thread(target=end)
    end_worker.start()
    assert ending.wait(1)
    wait_for(lambda: tool._episode._episode_fenced)
    wait_for(lambda: not agent._episode.status()["admission_open"])
    proceed.set()
    begin_worker.join(3)
    end_worker.join(3)
    assert not end_worker.is_alive()
    tool._ledger.stop()


def _ignore_error(function):
    try:
        function()
    except Exception:
        pass


@run_async
async def test_cleanup_owns_pending_start_and_no_active_publish_after_close(
    rig, monkeypatch
):
    tool, indicator = rig
    entered, proceed = threading.Event(), threading.Event()
    start = indicator.start

    def blocked(state="viewing"):
        entered.set()
        assert proceed.wait(3)
        return start(state)

    indicator.start = blocked
    backend_closes = []
    tool._backend.close = lambda: backend_closes.append(True)
    monkeypatch.setattr(cu, "_select_and_build", lambda cfg: tool)
    coordinator = MockCoordinator()
    mounted = await cu.mount(coordinator)
    controller = coordinator.get_capability("computer_use.episodes")
    beginning = asyncio.create_task(controller.begin())
    assert await asyncio.to_thread(entered.wait, 2)
    cleaning = asyncio.create_task(mounted())
    await asyncio.sleep(0.02)
    assert not cleaning.done() and not backend_closes
    assert controller.cached_status()["admission_open"] is False
    proceed.set()
    with pytest.raises((EpisodeError, cu.BackendError)):
        await beginning
    await cleaning
    assert indicator.closed and backend_closes == [True]
    assert not tool.episode_status()["admission_open"]
    assert coordinator.get_capability("computer_use.episodes") is None


@run_async
async def test_cleanup_retains_capability_and_backend_until_indicator_settles(
    rig, monkeypatch
):
    tool, indicator = rig
    backend_closes = []
    tool._backend.close = lambda: backend_closes.append(True)
    real_close = indicator.close
    indicator.close = lambda: {
        "closed": False,
        "surface_absent": False,
        "process_settled": False,
        "helper_exit": None,
    }
    monkeypatch.setattr(cu, "_select_and_build", lambda cfg: tool)
    coordinator = MockCoordinator()
    mounted = await cu.mount(coordinator)
    controller = coordinator.get_capability("computer_use.episodes")
    await controller.begin()
    with pytest.raises(RuntimeError, match="indicator settlement"):
        await mounted()
    status = controller.cached_status()
    assert status["release_confirmed"] is True
    assert status["indicator_settled"] is False
    assert status["state"] == "interrupted"
    assert not backend_closes
    assert coordinator.get_capability("computer_use.episodes") is controller
    indicator.close = real_close
    await mounted()
    assert backend_closes == [True]
    assert coordinator.get_capability("computer_use.episodes") is None


@run_async
async def test_remote_end_drains_controller_late_hold_registration(rig, monkeypatch):
    tool, agent, target = remote_rig()
    entered, proceed = threading.Event(), threading.Event()
    register = tool._hold_mouse_button

    def delayed(*args, **kwargs):
        entered.set()
        assert proceed.wait(3)
        return register(*args, **kwargs)

    monkeypatch.setattr(tool, "_hold_mouse_button", delayed)
    down = asyncio.create_task(
        tool.execute({"action": "left_mouse_down", "coordinate": [1, 1]})
    )
    assert await asyncio.to_thread(entered.wait, 2)
    ending = asyncio.create_task(asyncio.to_thread(tool.end_episode))
    await asyncio.sleep(0.02)
    assert not ending.done()
    assert tool._episode_workers == 1
    assert len(target.mouse_downs) == 1
    proceed.set()
    assert (await down).success
    result = await ending
    assert result["state"] == "released"
    assert tool._episode_workers == 0 and not tool._mouse_pending
    assert not tool._ledger.held_tokens and not agent._ledger.held_tokens
    assert len(target.mouse_ups) == 1
    tool.begin_episode(explicit=True)
    tool._ledger._on_deadman()
    assert len(target.mouse_ups) == 1  # no stale cleanup can touch a new generation
    tool.end_episode()
    tool._ledger.stop()


@run_async
async def test_explicit_fresh_generation_after_settled_stop_not_old_token_revival(rig):
    tool, _ = rig
    controller = cu.EpisodeController(tool)
    first = await controller.begin()
    old = first["identity"]["generation"]
    controller.fence(old, interrupted=True)
    stopped = await controller.end(old, interrupted=True)
    assert stopped["release_confirmed"] and stopped["indicator_settled"]
    assert stopped["state"] == "interrupted"
    assert not (await tool.execute({"action": "screenshot"})).success
    # Host Resume supplies a fresh explicit begin, not a heartbeat/old binding.
    resumed = await controller.begin()
    assert resumed["identity"]["generation"] != old
    with pytest.raises(cu.BackendError):
        controller.fence(old)
    with controller.bind(resumed["identity"]["generation"]):
        assert (await tool.execute({"action": "screenshot"})).success


def test_remote_more_than_129_normal_generations_do_not_disconnect():
    tool, agent, _ = remote_rig()
    for _ in range(132):
        tool.begin_episode(explicit=True)
        ended = tool.end_episode()
        assert ended["state"] == "released"
        assert not agent._disconnected.is_set()
    tool._ledger.stop()


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("failure", ["stop", "expiry", "failed_start"])
@run_async
async def test_fresh_explicit_recovery_after_terminal_failure(rig, remote, failure):
    local, _ = rig
    tool = remote_rig()[0] if remote else local
    controller = cu.EpisodeController(tool)
    original_factory = tool._cfg.get("_indicator_factory")
    agent = None
    if remote:
        # Use the actual RemoteAgent owned by the in-memory transport.
        agent = tool._backend._transport.agent
    factories = []

    def factory():
        indicator = Indicator()
        if failure == "failed_start" and not factories:
            indicator.healthy = False
        factories.append(indicator)
        return indicator

    if remote:
        agent._indicator_factory = factory
    else:
        tool._cfg["_indicator_factory"] = factory
    if failure == "failed_start":
        with pytest.raises((cu.BackendError, EpisodeError)):
            await controller.begin()
    else:
        await controller.begin()
    old = tool._episode_identity["generation"]
    if failure == "expiry":
        episode = agent._episode if remote else tool._episode
        episode._deadline = time.monotonic() - 1
        assert episode.status()["state"] == "interrupted"
    else:
        controller.fence(old, interrupted=True)
    ended = await controller.end(old, interrupted=True)
    assert ended["state"] == "interrupted"
    assert ended["release_confirmed"] and ended["indicator_settled"]
    assert not (await tool.execute({"action": "key", "text": "A"})).success
    resumed = await controller.begin()
    fresh = resumed["identity"]["generation"]
    assert fresh != old
    with pytest.raises((cu.BackendError, EpisodeError)):
        await controller.heartbeat(old)
    with controller.bind(fresh):
        if remote:
            assert (
                await cu.DesktopTool(tool).execute({"action": "get_clipboard"})
            ).success
        else:
            assert (await tool.execute({"action": "screenshot"})).success
    await controller.end(fresh)
    if remote:
        tool._ledger.stop()
    elif original_factory is not None:
        tool._cfg["_indicator_factory"] = original_factory


@run_async
async def test_recovery_requires_settlement_and_preserves_durable_halt(rig):
    tool, _ = rig
    controller = cu.EpisodeController(tool)
    old = (await controller.begin())["identity"]["generation"]
    controller.fence(old)
    with pytest.raises(cu.BackendError):
        await controller.begin()  # Terminal label alone isn't release evidence.
    await controller.end(old, interrupted=True)
    guard = object()
    tool._coexistence_guard = guard
    await controller.begin()
    assert tool._coexistence_guard is guard  # No guard replacement/halt reset.


def test_remote_highwater_refuses_retired_replays_and_late_wrong_owner_revokes():
    tool, agent, _ = remote_rig()
    old = tool.begin_episode()["identity"]
    tool.end_episode()
    current = tool.begin_episode(explicit=True)["identity"]
    # Current target remains active; stale begin never recaptures a new panel.
    assert not agent._dispatch(Request(100, "episode_begin", {"identity": old})).ok
    for identity in (old, {**current, "owner": "other"}):
        agent._episode_notice(Request(101, "episode_revoke", {"identity": identity}))
    assert agent._episode.status()["admission_open"]
    assert not agent._dispatch(Request(102, "key", {"combo": "A", "_episode": old})).ok
    assert agent._dispatch(Request(103, "key", {"combo": "A", "_episode": current})).ok
    assert len(agent._revoked_generations) == 0
    tool.end_episode()
    tool._ledger.stop()


def test_remote_run_finally_stops_ledger_even_if_indicator_close_raises():
    agent = RemoteAgent(_FakeBackend())
    released = []
    agent._ledger.hold("key", "owned", lambda: released.append(True))

    class BrokenEpisode:
        def status(self):
            return {"identity": {}}

        def fence(self, *args, **kwargs):
            pass

        def close(self, identity):
            raise RuntimeError("inert renderer close failure")

    agent._episode = BrokenEpisode()
    with pytest.raises(RuntimeError, match="renderer close"):
        agent.run(io.StringIO(""), io.StringIO())
    assert released == [True]
    assert not agent._ledger.held_tokens


def test_ordered_pending_revoke_compaction_preserves_late_begin_fence():
    tool, agent, _ = remote_rig()
    identities = []
    for _ in range(132):
        identity = {
            "owner": "pending",
            "target": agent._episode_target,
            "generation": new_episode_generation(),
        }
        identities.append(identity)
        agent._episode_notice(Request(1, "episode_revoke", {"identity": identity}))
        assert not agent._dispatch(
            Request(2, "episode_begin", {"identity": identity})
        ).ok
        assert not agent._disconnected.is_set()
        assert len(agent._revoked_generations) == 0
    for identity in (identities[0], identities[-1]):
        assert not agent._dispatch(
            Request(3, "episode_begin", {"identity": identity})
        ).ok
    assert tool.begin_episode()["state"] == "viewing"
    tool.end_episode()
    tool._ledger.stop()


def test_normal_generations_across_shared_transport_owners_use_same_order_domain():
    first, agent, _ = remote_rig()
    other_backend = RemoteBackend({"_transport": first._backend._transport})
    other_backend._connected = True
    other_backend.handshake = first._backend.handshake
    second = cu.ComputerTool(other_backend, {"read_only": False, "gate_writes": False})
    second._episode_enabled = True
    second._announced = True
    for index in range(132):
        owner = first if index % 2 == 0 else second
        assert owner.begin_episode(explicit=True)["state"] == "viewing"
        assert owner.end_episode()["indicator_settled"]
        assert not agent._disconnected.is_set()
    first._ledger.stop()


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("refusal", ["revoked", "other_owner"])
@pytest.mark.parametrize("disposition", ["recover", "cleanup"])
@run_async
async def test_definitive_remote_begin_refusal_settles_only_rejected_owner(
    monkeypatch, previous, refusal, disposition
):
    tool, agent, target = remote_rig()
    controller = cu.EpisodeController(tool)
    if previous:
        old = (await controller.begin())["identity"]["generation"]
        await controller.end(old)
    other = None
    if refusal == "other_owner":
        other = {
            "owner": "other",
            "target": agent._episode_target,
            "generation": new_episode_generation(),
        }
        assert agent._dispatch(Request(1, "episode_begin", {"identity": other})).ok
        assert agent._dispatch(
            Request(2, "mouse_down", {"button": "left", "_episode": other})
        ).ok
    held = list(agent._ledger.held_tokens)
    ups = list(target.mouse_ups)
    transport = tool._backend._transport
    send = transport.send
    calls = []

    def refused_begin(line):
        request = Request(**json.loads(line))
        calls.append(request.op)
        if request.op == "episode_begin" and refusal == "revoked":
            agent._episode_notice(
                Request(99, "episode_revoke", {"identity": request.args["identity"]})
            )
        return send(line)

    monkeypatch.setattr(transport, "send", refused_begin)
    closes = []
    monkeypatch.setattr(transport, "close", lambda: closes.append(True), raising=False)
    try:
        with pytest.raises(cu.BackendError):
            await controller.begin()
        identity = dict(tool._episode_identity)
        # The refusal remains a failed task, not an invented Released badge.
        status = await controller.status()
        assert status["identity"] == identity and status["state"] == "interrupted"
        assert status["target_adopted"] is False
        assert status["release_confirmed"] and status["indicator_settled"]
        assert not (await tool.execute({"action": "key", "text": "A"})).success
        result = await controller.end(identity["generation"], interrupted=True)
        assert result["release_confirmed"] and result["workers"] == 0
        assert calls.count("episode_begin") == 1  # Queries/end never replay begin.
        assert agent._ledger.held_tokens == held and target.mouse_ups == ups
        assert not agent._dispatch(
            Request(100, "key", {"combo": "A", "_episode": identity})
        ).ok
        assert not agent._dispatch(
            Request(101, "episode_begin", {"identity": identity})
        ).ok
        if disposition == "cleanup":
            monkeypatch.setattr(cu, "_select_and_build", lambda cfg: tool)
            mounted = await cu.mount(MockCoordinator())
            await mounted()
            assert closes == [True]
            assert agent._ledger.held_tokens == held and target.mouse_ups == ups
            if other:
                assert agent._episode.status(other)["admission_open"]
            return
        if other:
            assert agent._episode.status(other)["admission_open"]
            assert agent._dispatch(Request(102, "episode_end", {"identity": other})).ok
        monkeypatch.setattr(transport, "send", send)
        fresh = await controller.begin()
        assert fresh["identity"] != identity
        await controller.end(fresh["identity"]["generation"])
    finally:
        if agent._episode:
            agent._episode.close(agent._episode.status()["identity"])
        tool._ledger.stop()


@pytest.mark.parametrize(
    "fault",
    [
        "lost_refusal",
        "lost_adopted",
        "generic_error",
        "wrong_id",
        "wrong_identity",
        "extra",
        "adopted",
        "bad_reason",
    ],
)
@run_async
async def test_remote_begin_without_exact_refusal_proof_retains_unknown_custody(
    monkeypatch, fault
):
    tool, agent, target = remote_rig()
    backend = tool._backend
    transport = backend._transport
    send = transport.send
    calls = []

    def corrupted(line):
        request = Request(**json.loads(line))
        calls.append(request.op)
        if request.op != "episode_begin":
            return send(line)
        if fault != "lost_adopted":
            agent._episode_notice(
                Request(99, "episode_revoke", {"identity": request.args["identity"]})
            )
        raw = json.loads(send(line))
        if fault.startswith("lost"):
            raise cu.BackendError("inert missing reply")
        if fault == "generic_error":
            raw["error"].pop("data")
        elif fault == "wrong_id":
            raw["id"] += 100
        else:
            data = raw["error"]["data"]
            if fault == "wrong_identity":
                data["identity"]["owner"] = "not-this-owner"
            elif fault == "extra":
                data["extra"] = True
            elif fault == "adopted":
                data["adopted"] = True
            else:
                data["reason"] = []
        return json.dumps(raw).encode()

    monkeypatch.setattr(transport, "send", corrupted)
    try:
        with pytest.raises((cu.BackendError, ValueError)):
            await cu.EpisodeController(tool).begin()
        assert backend._episode_fenced
        status = cu.EpisodeController(tool).cached_status()
        assert status["admission_open"] is False
        assert not status["release_confirmed"]
        assert not status["indicator_settled"]
        with pytest.raises(cu.BackendError):
            backend.key("A")
        assert calls == ["episode_begin"]
        if fault == "lost_adopted":
            # Reconcile actual adoption by query/end, never a repeated begin.
            result = tool.end_episode(interrupted=True)
            assert result["release_confirmed"]
        else:
            with pytest.raises(cu.BackendError):
                tool.end_episode(interrupted=True)
            assert not backend._episode_status_cache["release_confirmed"]
    finally:
        if agent._episode:
            agent._episode.close(agent._episode.status()["identity"])
        tool._ledger.stop()


@run_async
async def test_not_adopted_receipt_cannot_ack_controller_pending_input(monkeypatch):
    tool, agent, _ = remote_rig()
    transport = tool._backend._transport
    send = transport.send

    def revoked(line):
        request = Request(**json.loads(line))
        if request.op == "episode_begin":
            agent._episode_notice(
                Request(99, "episode_revoke", {"identity": request.args["identity"]})
            )
        return send(line)

    monkeypatch.setattr(transport, "send", revoked)
    try:
        with pytest.raises(cu.BackendError):
            await cu.EpisodeController(tool).begin()
        tool._mouse_pending["mouse:left"] = {}
        releases = []
        tool._ledger.hold("mouse", "mouse:left", lambda: releases.append(True))
        assert not tool.episode_status()["release_confirmed"]
        assert not cu.EpisodeController(tool).cached_status()["release_confirmed"]
        assert not tool.end_episode()["release_confirmed"]
        assert tool._ledger.held_tokens == ["mouse:left"] and releases == []
    finally:
        tool._mouse_pending.clear()
        tool._ledger.stop()


def test_begin_refusal_wire_roundtrip_and_adopted_or_invalid_have_no_proof():
    tool, agent, _ = remote_rig()
    current = tool.begin_episode()["identity"]
    try:
        agent._episode.fence(current)
        # Already-adopted/fenced generations must never get no-adoption proof.
        adopted = agent._dispatch(Request(10, "episode_begin", {"identity": current}))
        assert not adopted.ok and adopted.error_data is None
        malformed = agent._dispatch(
            Request(11, "episode_begin", {"identity": {**current, "target": "wrong"}})
        )
        assert not malformed.ok and malformed.error_data is None
        rejected = {**current, "generation": new_episode_generation()}
        response = agent._dispatch(Request(12, "episode_begin", {"identity": rejected}))
        assert not response.ok and response.error_type == "EpisodeBeginRefused"
        decoded = Response.decode(response.encode())
        assert decoded == response
        assert decoded.error_data["identity"] == rejected
        assert decoded.error_data["adopted"] is False
        replay = agent._dispatch(Request(13, "episode_begin", {"identity": rejected}))
        assert not replay.ok and replay.error_data is None
    finally:
        tool.end_episode(interrupted=True)
        tool._ledger.stop()


@run_async
async def test_public_episode_begin_unsupported_does_not_allocate_or_break_cleanup(
    monkeypatch,
):
    tool = cu.ComputerTool(Backend())

    def no_disclosure():
        pytest.fail("unsupported lifecycle must not allocate a disclosure surface")

    monkeypatch.setattr(tool, "_ensure_announced", no_disclosure)
    result = await cu.DesktopTool(tool).execute({"action": "begin_episode"})
    assert result.output["state"] == "unavailable"
    assert tool._episode is None and tool._episode_identity is None


@pytest.mark.parametrize(
    "mode", ["console_unavailable", "console_user_mismatch", "die", "stale"]
)
@run_async
async def test_actual_adapter_failure_settlement_allows_bundle_cleanup(
    rig, monkeypatch, mode
):
    from test_macos_indicator import inert_indicator

    tool, _ = rig
    indicator = inert_indicator(monkeypatch, mode)
    tool._cfg["_indicator_factory"] = lambda: indicator
    backend_closes = []
    tool._backend.close = lambda: backend_closes.append(True)
    monkeypatch.setattr(cu, "_select_and_build", lambda cfg: tool)
    coordinator = MockCoordinator()
    mounted = await cu.mount(coordinator)
    controller = coordinator.get_capability("computer_use.episodes")
    try:
        with pytest.raises((cu.BackendError, EpisodeError)):
            await controller.begin()
        snapshot = indicator.status()
        assert snapshot["state"] == "interrupted" and not snapshot["healthy"]
        assert snapshot["fault_settled"] and snapshot["process_settled"]
        assert not snapshot["surface_absent"]  # Resource proof != native pixels/ack.
        await mounted()
        status = tool.episode_status()
        assert status["state"] == "interrupted"
        assert status["release_confirmed"] and status["indicator_settled"]
        assert backend_closes == [True]
    finally:
        indicator.abort()
        if indicator._proc is not None and indicator._proc.stderr:
            indicator._proc.stderr.close()


@pytest.mark.parametrize(
    "outcome", ["unknown", "wait_error", "no_returncode", "killed", "never_launched"]
)
def test_actual_adapter_resource_faults_reconcile_without_fabricated_release(outcome):
    from test_macos_indicator import SettlementProcess, adapter

    indicator = adapter.MacOSIndicator()
    if outcome != "never_launched":
        indicator._proc = SettlementProcess(outcome)
    indicator._fail("reply_timeout")
    identity = {"owner": "o", "target": "t", "generation": "g"}
    episode = Episode("t", lambda: indicator, lambda: True)
    with pytest.raises(EpisodeError):
        episode.begin(identity)
    result = episode.close(identity)
    assert result["state"] == "interrupted" and result["release_confirmed"]
    if outcome in {"killed", "never_launched"}:
        assert result["indicator_settled"]
    else:
        assert not result["indicator_settled"]
        indicator._proc.outcome = "exit"
        assert episode.close(identity)["indicator_settled"]
    assert not indicator.status()["surface_absent"]
    assert not indicator.status()["healthy"]


def test_fault_settlement_cannot_retire_unconfirmed_held_input():
    from test_macos_indicator import adapter

    indicator = adapter.MacOSIndicator()
    indicator._fail("reply_timeout")
    indicator.close()
    assert indicator.status()["fault_settled"]
    identity = {"owner": "o", "target": "t", "generation": "g"}
    episode = Episode("t", lambda: indicator, lambda: False)
    with pytest.raises(EpisodeError):
        episode.begin(identity)
    result = episode.close(identity)
    assert not result["release_confirmed"] and not result["indicator_settled"]


@pytest.mark.parametrize("late_count", [1, 3])
def test_old_already_entered_drains_cannot_release_new_owner_hold(rig, late_count):
    tool, _ = rig
    ledger = HeldInputLedger(deadman_seconds=100)
    tool._ledger = ledger
    tool.begin_episode()
    episode, identity = tool._episode, tool._episode_identity
    episode.fence(identity)
    entered = [threading.Event() for _ in range(late_count)]
    proceed = threading.Event()
    transition = episode._transition

    class Gate:
        def __enter__(self):
            name = threading.current_thread().name
            if name.startswith("old-drain-"):
                entered[int(name.rsplit("-", 1)[1])].set()
                assert proceed.wait(3)
            transition.acquire()

        def __exit__(self, *_):
            transition.release()

    episode._transition = Gate()
    late = [
        threading.Thread(
            target=episode.end, args=(identity,), name=f"old-drain-{index}"
        )
        for index in range(late_count)
    ]
    for thread in late:
        thread.start()
    assert all(event.wait(2) for event in entered)
    assert tool.end_episode(interrupted=True)["indicator_settled"]
    fresh = tool.begin_episode(explicit=True)["identity"]
    released = []
    ledger.hold("mouse", "new-owner", lambda: released.append(True))
    try:
        proceed.set()
        for thread in late:
            thread.join(2)
            assert not thread.is_alive()
        assert fresh != identity
        assert released == [] and ledger.held_tokens == ["new-owner"]
    finally:
        proceed.set()
        ledger.stop()


@pytest.mark.parametrize("settled", [False, True])
def test_retarget_from_interrupted_requires_full_settlement(rig, monkeypatch, settled):
    from test_retarget import _FakeLocalBackend

    tool, indicator = rig
    tool.begin_episode()
    tool.fence_episode(tool._episode_identity["generation"])
    close = indicator.close
    if not settled:
        indicator.close = lambda: {"closed": False, "process_settled": False}
    else:
        assert tool.end_episode(interrupted=True)["indicator_settled"]
    old_backend = tool._backend
    new_backend = _FakeLocalBackend("retarget-settled-interrupted")
    selected = []

    def select(config):
        selected.append(config)
        return new_backend

    monkeypatch.setattr(cu, "select_backend", select)
    result = tool.retarget("local")
    assert result.success is settled
    if settled:
        assert tool._backend is new_backend
        assert tool._binding.read_only is False
    else:
        assert not selected and tool._backend is old_backend
        indicator.close = close


@pytest.mark.parametrize("failure", ["before_start", "non_os_launch"])
def test_episode_start_exception_owns_actual_adapter_never_launched_settlement(
    monkeypatch, failure
):
    from test_macos_indicator import adapter

    indicator = adapter.MacOSIndicator()

    def broken(*args, **kwargs):
        raise ValueError("inert non-OS startup failure")

    if failure == "before_start":
        monkeypatch.setattr(indicator, "start", broken)
    else:
        monkeypatch.setattr(adapter.sys, "platform", "darwin")
        monkeypatch.setattr(indicator, "_launch", broken)
    episode = Episode("t", lambda: indicator, lambda: True)
    identity = {"owner": "o", "target": "t", "generation": "g"}
    with pytest.raises(ValueError):
        episode.begin(identity)
    result = episode.close(identity)
    assert indicator.status()["settlement_basis"] == "never_launched"
    assert indicator.status()["process_settled"] is True
    assert result["indicator_settled"] and result["release_confirmed"]
    assert result["state"] == "interrupted" and not result["admission_open"]


def test_remote_edge_runner_addresses_registered_fixture_and_keeps_stop(monkeypatch):
    from amplifier_module_tool_computer_use import edge_media
    from amplifier_module_tool_computer_use.wire import is_retryable

    backend, indicator = _FakeBackend(), Indicator()
    backend.name = "macos"
    delivered = []
    enrolled = []
    window = MockEdgeWindow(delivered)
    monkeypatch.setattr(edge_media, "MacEdgeFixture", lambda *args: window)
    agent = RemoteAgent(
        backend,
        read_only=False,
        require_episode=True,
        indicator_factory=lambda: indicator,
        edge_media_launcher=lambda: (
            enrolled.append(True)
            or {
                "process": object(),
                "profile": "/private/test-profile",
                "url": "http://localhost:8123/media",
                "check_binding": lambda: None,
            }
        ),
    )
    identity = {
        "owner": "fixture",
        "target": agent._episode_target,
        "generation": new_episode_generation(),
    }
    try:
        assert agent._dispatch(Request(1, "episode_begin", {"identity": identity})).ok

        def step(**args):
            return agent._dispatch(Request(2, "edge_media_step", args))

        assert not is_retryable("edge_media_step")
        assert not agent._dispatch(
            Request(2, "key", {"_episode": identity, "combo": "A"})
        ).ok
        assert not step(control="unknown", _episode=identity).ok
        assert not step(control="mute").ok
        assert not step(control="mute", _episode=identity, pid=12).ok
        assert not enrolled
        assert step(control="mute", _episode=identity).result == {"dispatched": False}
        assert delivered == []
        agent._edge_fixture[1]._quiet_since -= 6
        assert step(control="mute", _episode=identity).result == {"dispatched": True}
        assert delivered == ["original mute button"]
        assert agent._episode_notice(
            Request(3, "episode_revoke", {"identity": identity})
        )
        assert not step(control="mute", _episode=identity).ok
        assert delivered == ["original mute button"] and enrolled == [True]
    finally:
        agent._dispatch(Request(4, "episode_end", {"identity": identity}))
        agent._ledger.stop()


class MockEdgeWindow:
    def __init__(self, delivered):
        self.delivered = delivered

    def idle_seconds(self):
        return 30

    def foreground(self):
        return True

    def locate(self, control):
        assert control == "mute"
        return "original mute button"

    def press(self, recipient):
        self.delivered.append(recipient)


@run_async
async def test_remote_media_host_rechecks_stop_after_zero_input_reply(monkeypatch):
    from unittest.mock import Mock

    from amplifier_module_tool_computer_use import edge_media

    tool, agent, target = remote_rig()
    target.name = tool._backend.presence_platform = "macos"
    guard = Mock()
    guard.check_sponsored_halt.side_effect = [
        None,
        None,
        PermissionError("operator stopped"),
    ]
    tool._coexistence_guard = guard
    delivered = []
    monkeypatch.setattr(
        edge_media, "MacEdgeFixture", lambda *args: MockEdgeWindow(delivered)
    )
    agent._edge_media_launcher = lambda: {
        "process": object(),
        "profile": "/private/test-profile",
        "url": "http://localhost/media",
        "check_binding": lambda: None,
    }
    try:
        tool.begin_episode()
        with pytest.raises(PermissionError, match="operator stopped"):
            await tool.remote_edge_media_step("mute")
        assert agent._edge_fixture is not None
        assert guard.check_sponsored_halt.call_count == 3
        assert delivered == []
    finally:
        tool.end_episode()
        agent._ledger.stop()
        tool._ledger.stop()


@run_async
async def test_remote_media_remains_pending_during_long_activity(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    tool, agent, target = remote_rig()
    target.name = tool._backend.presence_platform = "macos"
    tool._coexistence_guard = Mock()
    clock = Mock(return_value=0)
    monkeypatch.setattr(cu, "time", SimpleNamespace(monotonic=clock, time=time.time))
    attempts = []

    def dispatch(identity, control):
        attempts.append((dict(identity), control))
        clock.return_value = 120
        return len(attempts) == 2

    monkeypatch.setattr(tool._backend, "edge_media_step", dispatch)
    try:
        identity = tool.begin_episode()["identity"]
        await tool.remote_edge_media_step("mute")
        assert attempts == [(identity, "mute")] * 2
    finally:
        tool.end_episode()
        agent._ledger.stop()
        tool._ledger.stop()


@run_async
@pytest.mark.parametrize(
    "outcome",
    ["allow", "deny", "stop_during_approval", "stop_after_wait", "new_activity"],
)
async def test_desktop_chat_edge_resume(monkeypatch, outcome):
    from dataclasses import replace
    from unittest.mock import Mock

    from amplifier_module_tool_computer_use.halt_state import (
        PERSISTED_STOP_BASIS,
        PersistedHalt,
    )

    tool, agent, target = remote_rig()
    desktop = cu.DesktopTool(tool)
    target.name = tool._backend.presence_platform = "macos"

    def schema():
        return desktop.input_schema["properties"]

    assert "edge_media_step" not in schema()["action"]["enum"]
    tool._backend.handshake["capabilities"] = ["edge_media_fixture"]
    assert "edge_media_step" in schema()["action"]["enum"]
    assert "mute" in schema()["control"]["enum"]
    key = cu._halt_key(tool._backend)
    record = PersistedHalt(
        key,
        100,
        "halted: a human at this machine produced input 1ms ago",
        1,
        500,
        10,
        True,
    )
    records = {key: record}
    monkeypatch.setattr(cu, "load_halt", records.get)
    guard = Mock()

    def check():
        raise cu.HaltedError(records[key].to_snapshot())

    guard.check_sponsored_halt.side_effect = check
    tool._coexistence_guard = guard
    decisions, attempts = [], []

    async def decide(prompt, options, timeout, default):
        assert options == ["Allow", "Deny"] and default == "deny" and timeout > 0
        assert tool._backend.user_host in prompt
        decisions.append(tool._backend.user_host)
        if outcome == "stop_during_approval":
            records[key] = replace(record, basis=PERSISTED_STOP_BASIS)
        return "Deny" if outcome == "deny" else "Allow"

    coordinator = MockCoordinator()
    coordinator.register_capability("approval.interactive", True)
    coordinator.approval_system = Mock(interactive=True, request_approval=decide)
    monkeypatch.setattr(cu, "_select_and_build", lambda cfg: tool)
    mounted = await cu.mount(coordinator)
    desktop = coordinator.get("tools", "desktop")

    def deliver(identity, control):
        attempts.append(control)
        if outcome == "stop_after_wait":
            records[key] = replace(record, basis=PERSISTED_STOP_BASIS)
            return False
        if outcome == "new_activity":
            records[key] = replace(record, detected_at=101)
            return False
        return True

    monkeypatch.setattr(tool._backend, "edge_media_step", deliver)
    try:
        tool.begin_episode()
        call = {"action": "edge_media_step", "control": "mute"}
        for extra in ({"approved": True}, {"window": "other"}):
            assert not (await desktop.execute({**call, **extra})).success
        assert not (await desktop.execute({**call, "control": "type"})).success
        assert not decisions and not attempts
        result = await desktop.execute(call)
        assert result.success is (outcome == "allow")
        if outcome == "allow":
            assert (await desktop.execute(call)).success
            assert attempts == ["mute", "mute"]
            with pytest.raises(cu.HaltedError):
                guard.check_sponsored_halt()
        elif outcome in ("new_activity", "stop_after_wait"):
            assert attempts == ["mute"]
        else:
            assert not attempts
        assert decisions == [tool._backend.user_host]
    finally:
        await mounted()
        agent._ledger.stop()
        tool._ledger.stop()


@run_async
@pytest.mark.parametrize(
    "answer", ["go ahead", "no", "cancel", "stop", "other connection"]
)
async def test_codex_edge_reply_belongs_to_live_request(monkeypatch, answer):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from amplifier_module_tool_computer_use.halt_state import PersistedHalt

    tool, agent, target = remote_rig()
    target.name = tool._backend.presence_platform = "macos"
    tool._backend.handshake["capabilities"] = ["edge_media_fixture"]
    key = cu._halt_key(tool._backend)
    record = PersistedHalt(
        key,
        100,
        "halted: a human at this machine produced input 1ms ago",
        1,
        500,
        10,
        True,
    )
    monkeypatch.setattr(cu, "load_halt", {key: record}.get)
    guard = Mock()
    guard.check_sponsored_halt.side_effect = cu.HaltedError(record.to_snapshot())
    tool._coexistence_guard = guard
    dispatch = Mock(return_value=True)
    monkeypatch.setattr(tool._backend, "edge_media_step", dispatch)
    controller = cu.EpisodeController(tool)
    handlers, forms = {}, []
    session = Mock()
    request = SimpleNamespace(session=session)
    server = Mock()
    server.tool.side_effect = lambda: lambda f: handlers.setdefault(f.__name__, f)
    server.get_context.return_value = SimpleNamespace(
        request_context=request, request_id=17
    )

    async def form(**kw):
        forms.append(kw)
        if answer == "stop":
            await handlers["stop_edge_test"]()
        return SimpleNamespace(
            action="cancel" if answer == "cancel" else "accept",
            content={"answer": "go ahead" if answer == "stop" else answer},
        )

    session.elicit_form = form
    try:
        identity = tool.begin_episode()["identity"]
        async with controller.codex_edge_tools(
            identity["generation"], server=server, session=session
        ):
            if answer == "other connection":
                request.session = object()
            step = handlers["edge_media_step"]
            if answer == "go ahead":
                assert await step("mute") == {"dispatched": True}
                dispatch.assert_called_once_with(identity, "mute")
            else:
                with pytest.raises((PermissionError, cu.BackendError)):
                    await step("mute")
                dispatch.assert_not_called()
            if answer != "other connection":
                assert len(forms) == 1
                assert forms[0]["related_request_id"] == 17
                assert tool._backend.user_host in forms[0]["message"]
            else:
                assert not forms
            with pytest.raises(cu.BackendError):
                async with controller.codex_edge_tools(
                    identity["generation"], server=server, session=Mock()
                ):
                    pytest.fail("a second chat adopted the same test")
        request.session = session
        count = dispatch.call_count
        with pytest.raises(PermissionError, match="connection is closed"):
            await step("mute")
        assert dispatch.call_count == count
    finally:
        tool.end_episode()
        agent._ledger.stop()
        tool._ledger.stop()
