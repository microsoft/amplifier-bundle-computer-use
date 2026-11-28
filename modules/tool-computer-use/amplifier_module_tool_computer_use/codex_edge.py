"""Codex MCP tools for one already-sponsored Edge test.

The embedding host supplies its authenticated, dedicated MCP session and
generation. This module neither opens a network listener nor selects a device.
"""

from __future__ import annotations

import asyncio

from .edge_media import MEDIA_CONTROLS


def _resume_message(target):
    return (
        f"Resume this Edge test window on {target} when idle? "
        "Keyboard or mouse activity pauses the test. Stop ends it."
    )


class CodexEdgeReplies:
    """Composer-side routing for one paired Codex app-server connection.

    Feed this object live app-server requests and locally submitted user input
    from the composer. Keep it outside the model's tool registry. Discard it
    when the transport closes. A reply can only consume a pending request.
    """

    def __init__(self, *, thread_id, server_name, target):
        self.thread_id = thread_id
        self.server_name = server_name
        self.target = target
        self.pending = None
        self.closed = False

    def requested(self, request_id, params):
        if (
            self.closed
            or params.get("threadId") != self.thread_id
            or params.get("serverName") != self.server_name
            or params.get("mode") != "form"
            or params.get("message") != _resume_message(self.target)
            or params.get("requestedSchema", {}).get("required") != ["answer"]
        ):
            return False
        # Overlapping prompts cannot be resolved by one ambiguous chat reply.
        if self.pending is not None and self.pending != request_id:
            self.close()
            return False
        self.pending = request_id
        return True

    def resolved(self, request_id):
        """Also retire prompts answered through the normal form or cancelled."""
        if self.pending == request_id:
            self.pending = None

    def close(self):
        self.closed = True
        self.pending = None

    def user_submitted(self, thread_id, text):
        if self.closed or thread_id != self.thread_id:
            return None
        reply = text.strip().casefold()
        if reply == "stop":
            self.close()
            return None  # The host still handles the original Stop.
        if self.pending is None or reply != "go ahead":
            return None
        request_id = self.pending
        self.resolved(request_id)
        return {
            "id": request_id,
            "result": {"action": "accept", "content": {"answer": "go ahead"}},
        }


def register_tools(controller, generation, server, session, *, disconnected):
    if session is None or not callable(getattr(session, "elicit_form", None)):
        raise ValueError("A paired MCP session with form support is required.")

    def current_request():
        if disconnected.is_set():
            raise PermissionError("The Edge test connection is closed.")
        ctx = server.get_context()
        if ctx.request_context.session is not session:
            raise PermissionError("This Edge test belongs to a different connection.")
        return ctx.request_id

    @server.tool()
    async def edge_media_step(control: str) -> dict:
        """Use one named media control in the paired Edge test window."""
        request_id = current_request()
        if control not in MEDIA_CONTROLS:
            raise ValueError(
                "Unknown Edge control. Available: " + ", ".join(sorted(MEDIA_CONTROLS))
            )

        async def ask(target):
            reply = await asyncio.wait_for(
                session.elicit_form(
                    message=_resume_message(target),
                    requestedSchema={
                        "type": "object",
                        "properties": {
                            "answer": {
                                "type": "string",
                                "title": "Type go ahead to resume",
                            }
                        },
                        "required": ["answer"],
                    },
                    related_request_id=request_id,
                ),
                timeout=300,
            )
            return (
                reply.action == "accept"
                and isinstance(reply.content, dict)
                and set(reply.content) == {"answer"}
                and isinstance(reply.content["answer"], str)
                and reply.content["answer"].strip().casefold() == "go ahead"
            )

        with controller.bind(generation):
            await controller.computer._remote_edge_media_step(control, ask)
        return {"dispatched": True}

    @server.tool()
    async def stop_edge_test() -> dict:
        """Stop the paired Edge test, including any pending idle retry."""
        current_request()
        return await controller.end(generation, interrupted=True)
