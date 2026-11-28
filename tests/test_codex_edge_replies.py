import asyncio

import pytest
from amplifier_module_tool_computer_use.codex_edge import (
    CodexEdgeReplies,
    _resume_message,
)


def test_only_a_live_user_reply_in_the_paired_chat_resolves_the_prompt():
    replies = CodexEdgeReplies(thread_id="thread", server_name="edge", target="mac")
    submit = replies.user_submitted
    assert submit("thread", "go ahead") is None
    form = {
        "threadId": "thread",
        "serverName": "edge",
        "message": _resume_message("mac"),
        "mode": "form",
        "requestedSchema": {"required": ["answer"]},
    }
    for key in ("threadId", "serverName", "message", "mode", "requestedSchema"):
        assert not replies.requested(
            1, {**form, key: {} if key == "requestedSchema" else "other"}
        )
    assert replies.requested(2, form)
    assert submit("different thread", "go ahead") is None
    assert submit("thread", "maybe go ahead later") is None
    assert submit("thread", "Go ahead") == {
        "id": 2,
        "result": {"action": "accept", "content": {"answer": "go ahead"}},
    }
    assert submit("thread", "go ahead") is None
    assert replies.requested(3, form)
    replies.resolved(3)
    assert submit("thread", "go ahead") is None
    assert replies.requested(4, form)
    assert not replies.requested(5, form)
    assert submit("thread", "go ahead") is None
    assert not replies.requested(6, form)

    stopped = CodexEdgeReplies(thread_id="thread", server_name="edge", target="mac")
    assert stopped.requested(7, form)
    assert stopped.user_submitted("thread", "Stop") is None
    assert stopped.user_submitted("thread", "go ahead") is None
    assert not stopped.requested(8, form)


def test_stdio_pair_rejects_other_threads_and_stop_survives_reconnect(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from amplifier_module_tool_computer_use.codex_edge_server import EdgeChat

    def detached():
        raise PermissionError("unpaired transport")

    monkeypatch.setattr(
        "amplifier_module_tool_computer_use.codex_edge_server.require_desktop_transport",
        detached,
    )
    tmp_path.chmod(0o700)

    def chat():
        return EdgeChat("ssh://user@mac", "http://localhost/fixture", "one", tmp_path)

    async def exercise():
        pair = chat()
        meta = SimpleNamespace(threadId="two")
        req = SimpleNamespace(meta=meta, session=object())
        ctx = SimpleNamespace(request_context=req)
        with pytest.raises(PermissionError):
            await pair.step(ctx, "mute")
        assert not list(tmp_path.iterdir())
        meta.threadId = "one"
        with pytest.raises(PermissionError, match="unpaired transport"):
            await pair.step(ctx, "mute")
        assert not list(tmp_path.iterdir())
        with pytest.raises(ValueError):
            await pair.step(ctx, "unknown")
        req.session = object()
        with pytest.raises(PermissionError):
            pair.request(ctx)
        await pair.stop()
        with pytest.raises(PermissionError, match="stopped"):
            await chat().step(ctx, "mute")

    with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
        runner.run(exercise())
