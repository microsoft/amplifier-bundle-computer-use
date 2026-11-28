# tool-computer-use

Exports explicit `computer_use.version=1` intent via `native_tool_spec`/ToolSpec extras.
Intent contains local screenshot/input operations, confirmed local limitations and
cached real screenshot-pixel dimensions when known. Window/geometry helpers also
remain available as ordinary `desktop` functions. No model or vendor wire facts live here.

Executes existing flat canonical calls and strict `{version: 1, actions: [...],
capture_after: bool}` batches. The whole batch is validated before disclosure/input;
durations are 0–60 seconds, coordinates screenshot pixels and scroll amounts wheel
notches. Writes pass read-only, approval, coexistence, halt and target-binding guards.
Cancellation may leave an uncertain worker in flight, but never schedules later input;
its band token is released only when that worker settles. Known keypress progress is
retained, without rollback/replay claims.

A successful `capture_after` batch returns a full final screenshot, reusing only a
terminal full screenshot. Earlier screenshots or cropped zooms are not sufficient.
Errors retain partial progress and are never disguised by recapture. ToolResult and
`__amplifier_computer_use__` text/images markers remain the result boundary.
Expected screenshot persistence/packaging failures produce an image-free failed
result, retaining settled batch summaries and progress without replay or recapture.
Successful captures provide a bounded, one-shot in-memory issuance handoff to the
companion hook's actual coordinator `tool:post` association; marker paths alone
cannot authorize local image reads.

Providers own model/endpoint support, native declarations, vendor unit translation,
safety requirements and replay. The companion hook projects copied generic histories.
Physical scaling, monitor origins, private capture storage, held-input cleanup and SSH
transport remain local mechanisms. Fresh, bounded qualification is checked through
`tests/fixtures/neutral-qualification.json` and its expected package bindings.
Retained historical evidence does not qualify neutral v1; expired or mismatched
current evidence fails the release consumer.

### macOS Edge media test fixtures

The local test launcher can call
`ComputerTool.bind_edge_media_fixture(process, profile, url)` in an already
active, disclosed control episode. Supply the launcher’s original Edge
`Popen`, private test profile directory, and exact loopback fixture URL. Bind
once while the dedicated browser has a single window. The returned run accepts
`press("mute")`, `press("unmute")`, `press("play")`, `press("pause")`,
`press("fullscreen")`, `press("exit_fullscreen")`, `press("volume_up")` and
`press("volume_down")` when Edge exposes the corresponding native control.

Each step waits up to 60 seconds for five seconds of quiet with the original
window in front. Activity postpones the step. The launcher retains responsibility
for the episode heartbeat and checking the resulting media state. Stop closes the
episode. An uncertain native acknowledgement retires the fixture binding.
For the visibility check, start with two fixture tabs in that same window and
pass the companion tab’s title as `companion_tab_title`. The run supports
`background_tab` and `restore_tab` only if Edge exposes both original tabs as
distinct accessibility elements. The installed SSH launcher also accepts `zoom_in`, `zoom_reset` and
`playback_key` in the original tab. A launcher supplying only accessibility
elements cannot send keyboard input.

A remote media test launcher can serve the same fixture on the regular runner
transport. In the target process that already owns the disposable Edge browser,
call `remote_agent.main(["--read-only=false"], edge_media_launcher=fixture)`.
The one-shot `fixture()` returns the launcher's original `process`, `profile`,
`url`, an optional `companion_tab_title` and a `check_binding` callback that
raises if the local test run has stopped. The caller keeps its existing Stop
and heartbeat handling active. No process, URL or window selector travels with
a media action.

On the sponsoring computer, await `ComputerTool.remote_edge_media_step("mute")`
in the active Mac episode. The caller checks the current write policy and the
target verifies the same episode and original fixture at each attempt. It
waits again only on a correlated reply that explicitly reports zero input.
While the sponsor keeps this episode alive, the user can keep using the Mac for more than a minute. Stop cancels the pending step. A lost reply ends the step. An ordinary SSH worker with no fixture launcher
cannot adopt an existing browser window.

For the installed SSH runner, set `edge_media_url` to the loopback URL served by the Mac test harness. The runner opens a separate Edge profile without requesting activation when the first admitted step finds the Mac idle. The target pins the window and document. Discovery and read-only connections start no browser.

In an interactive Amplifier chat with a writable Edge fixture, the mounted
`desktop` tool exposes `edge_media_step` and its named controls. If the
sponsoring controller has a saved activity pause for this Mac, the chat can
ask to resume the test window. An Allow response applies to that observation
and the current test episode. A changed record, an explicit Stop, or an ended
episode prevents further input under that decision. General desktop input
continues to observe the saved pause.

A Codex host can register the two scoped MCP tools for an existing episode:

```python
async with controller.codex_edge_tools(generation, server=server, session=paired_session):
    await connection.wait_closed()
```

The host supplies the private server and its authenticated Codex session before
tool discovery and keeps the episode heartbeat active. A saved activity pause
opens a form in that chat. Entering `go ahead` resumes the current test once the
Mac is idle. Stop and disconnect end the episode. This registration requires
an embedding host and does not change Codex's global tool configuration.

The disposable-macOS check in `release_checks/visible_edge_zoom.cjs` exercises
native Command+= to 200%, then Command+0 to reset. It uses a private browser
connection and per-tab zoom scope. A second window at the same origin detects
unintended input or shared zoom changes. The SSH launcher supplies a private browser pipe for its new Edge process. It
uses a companion tab to limit zoom to the test tab. No debugging port is opened.

For an app-server chat client, create one `CodexEdgeReplies` for the paired
thread, MCP server and target. Call `requested(id, params)` when that connection
receives `mcpServer/elicitation/request`. In the composer's user-submit handler,
send the response returned by `user_submitted(thread_id, text)` on the same
connection, if any. Clear the request with `resolved(id)` when it is answered
elsewhere or cancelled. Call `close()` on Stop, turn end and disconnect.
The adapter consumes one live reply. Chat history and tool output are never
inputs to the composer handler.

Install the `codex-edge` extra to expose the fixed window through a Codex stdio
MCP server. Configure `amplifier-codex-edge --thread THREAD --target SSH_URI
--url LOOPBACK_FIXTURE_URL --state-dir PRIVATE_RUN_DIRECTORY` in the host. The
run directory is unique to the test. The Linux stdio entry checks that the
installed Codex desktop service holds both ends opposite the tool. Independently
launched clients cannot start an episode by supplying the same thread ID. Discovery opens no device. The first
media command binds the original session and uses the host-supplied thread ID
and interactive form. Stop, loss of the connection, or a prior launch prevents
that run directory from opening a second window.
