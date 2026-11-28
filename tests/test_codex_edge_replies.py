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
