# Native agents

Use `simple-rua run --agent NAME` with a supported executable on `PATH`. The default `scripted` agent remains a trusted Python policy. The native CLIs are optional. Each uses a new process and session for one episode. The configured model must accept images and tool calls.

## Setup

- **Codex** uses the local Codex configuration and login. The CLI receives PNG attachments and a tool list restricted to the robot MCP server. Model and reasoning effort are optional.
- **Claude Code** uses the existing login in restricted mode. On macOS the adapter links the login keychain into the run's private `HOME` for the session. Setting `ANTHROPIC_API_KEY` selects API billing and bare mode. Each session has a fresh UUID. Its initial user message includes the task and PNGs in a single stream-JSON record. The process keeps the same session for subsequent tool results.
- **DeepSeek Harness** runs `dsh headless` with `DEEPSEEK_API_KEY`. A per-run profile enables the robot tools and disables unrelated tools. Some mount points reject directory sync with `EINVAL`. When a probe finds one along the private cache path, a Node preload handles that error only for those directories in the attachment plugin. File sync and integrity checks stay enabled.
- **Qwen Code** uses the OpenAI-compatible backend. Set `QWEN_BASE_URL` to the serving endpoint including its API prefix, such as `http://127.0.0.1:8000/v1`. Keep the token in `DASHSCOPE_API_KEY`. The endpoint appears in the launch record. Local vision models also need their matching image processor.
- **Antigravity CLI** uses `GEMINI_API_KEY` and a loopback relay by default. The relay limits the tool declarations and restores image parts that the CLI offloads to its private media cache. For a file-based login over SSH, sign in with `agy login`, then run with `AGY_USE_LOGIN=1` in a shell with `SSH_TTY` set. The login mode links the existing credential during the session and removes the link at cleanup. A permission hook allows native reads only for the two opening files that exist and that conversation's generated PNGs.
- **OpenCode v2** runs a private server per episode with an isolated configuration and data directory. Use a `provider/model` available without credentials. The adapter does not import your OpenCode login or provider keys. It attaches the opening PNGs with `--file`, disables automatic image resizing and grants only the current robot MCP tools. Use the robot's sandboxed `run` for Python. Check availability and limits separately before a live run.

The adapters were exercised with Codex 0.179.0, Claude Code 2.1.352, DeepSeek Harness 0.3.0-rc.3, Qwen Code 0.30.6, Antigravity CLI 1.6.0 and OpenCode 2.6.3. The OpenCode check used a local scripted model. Check image delivery and tool permissions after upgrading. Environment variables needed by the selected client are passed by name for detached runs. Never place keys in command arguments.

## Inputs and recording

SimpleRUA prepares the task, robot specifications and first measured state before launching the CLI. Relative paths point from the writable `work/` folder to read-only `obs/`. For a text-only task the current image is the only opening image. For an image goal the reference precedes the current view. All agents can use `view_image` and `observe`. A reference image also enables `observe_goal`. Time spent fetching images counts toward the task clock.

The sandboxed `run` tool applies to agent commands. The native CLI itself is a trusted local program. Review the CLI and provider settings before running it. Raw session records can contain prompts, images, tool output and account information. Use the replay for review and keep private traces local.

## Add an adapter

1. Implement [Harness](../src/simple_rua/agents/base.py) and add its class to [HARNESSES](../src/simple_rua/agents/__init__.py). Give it a unique CLI name. Declare any variables needed for detached sessions in `session_env`.
2. Implement `prepare(opening) -> Launch`. Use `opening.prompt()` for paths or `opening.prompt(attachments=True)` with `opening.images` for attachments. Use `self.robot(opening)` or `self.mcp_config(opening)` to bind only the advertised tools. Register temporary resources on `self.stack`.
3. Return the command, process environment, image delivery method and optional stdin path. The supervisor records the command and stdin path, starts the CLI in `work/` and saves raw JSONL. Keep credentials out of recorded inputs.
4. Implement `events(record)` to yield public message or agent error dictionaries. The environment owns motion and score events. Test with and without a goal, verify tool permissions, and check session cleanup. See [offline tests](../tests/test_agents.py).

## Optional timing evidence

The adapter owns all CLI-specific parsing. Environments select detailed host timing with `host_timing=2`. The existing two adapter methods remain sufficient to run an episode. Five hooks can supply additional evidence.

- `instrument(launch)` returns a Launch with per-episode telemetry enabled. Register cleanup on the adapter stack.
- `submitted(record)` identifies an explicit final submission. Leave it unset when only process exit is reliable.
- `host_events(trace)` yields native tool receipt intervals. Each tuple contains kind, name, native ID, start and optional end in host monotonic nanoseconds.
- `model_requests(trace)` yields one ModelRequest per identifiable request. Use a stable ID, optional measured start and end, a dictionary of milestone timestamps in host monotonic nanoseconds, and available native usage counters. Repeated content blocks from the same response share a request. Leave unsupported fields empty.
- `native_usage(trace)` yields token counters from independent completed-turn receipts.

Codex and Claude Code export timing spans through a per-session loopback OTLP collector. Each adapter filters the data before writing to disk. Neither adapter supplies a target-time policy. Timed episodes use the same launch, permissions, observations and tool interface as other sessions.

### Request telemetry and reconciliation

For detailed runs the supervisor writes private evidence after the episode finishes.
The clock and score never consume the model counters. A missing count is unknown.

- `trace/model_requests.jsonl` contains IDs, optional model and PID, status, H timestamps in monotonic nanoseconds, milestones and counters. A partial record can have no end. Unlinked usage is evidence only and is excluded from completed totals.
- `trace/model_usage.json` compares sums for complete requests with the native receipts. `verified` means input and output were available and all comparable totals matched. Inspect `completed_minus_native` for the actual set of compared counters. Other statuses are `unverified` (no comparable receipt), `partial`, `mismatch` and `unavailable`. Timing and delta coverage are reported separately.
- Reconstruct from saved native evidence with `python -m simple_rua.recording.requests RUN NEW_DIRECTORY`. This writes only to a new directory and exits nonzero unless verified. Use a new directory for each snapshot of a paused episode.

Codex uses the local OTLP/JSON collector in `recording/otlp.py`. Only its adapter interprets
the allowlisted fields in `codex-timing.jsonl`. The client request interval runs from
`stream_request` dispatch to the observed response terminal event. The enclosing sampling
span can include tool execution and is recorded separately. Multiple dispatches are
distinct attempts. A signal without a span ID is assigned only in an unambiguous window.
`text` and `arguments` mark the first observed deltas when available. Neither proves the
time of the first generated token. Never infer it from the span end.

Codex input includes cached input and output includes reasoning. Never add the
breakdowns or the native receipt to the request totals. Receipt-only evidence from other
adapters, including initial Claude stream usage, does not count as completed usage.

Claude Code combines its [native OTLP tracing](https://code.claude.com/docs/en/monitoring-usage#traces-beta)
with streaming JSON. The loopback collector stores only selected identifiers, model, status
and timing in `claude-timing.jsonl`. The adapter links a `claude_code.llm_request` span to
the streamed response by provider request ID. Its start and end cover a logical request,
including retries. `attempts` counts attempts and `points.attempt_1`, `attempt_2` and so on
mark the CLI's attempt events. A span can end after the last streamed block.
`ttft_ms` is the native delay to the first stream event on the responding attempt.
Each OTLP batch records a paired wall and monotonic clock sample to map times to H.
The CLI clock's precision and wall clock adjustments limit the accuracy of this mapping.

The stdout reader separately timestamps the outer `requesting` status, first response
receipt, first text, arguments and thinking deltas, cumulative usage and `message_stop`.
These are CLI observations. An interrupted request may have only a sampling start.
A missing span leaves request boundaries empty, even if a complete sampling interval
was observed. Never infer a send time by subtracting TTFT from the stdout timestamp.
Failed, cancelled, partial and unlinked records do not contribute to completed usage.
Compare `timed` and `with_sampling` against `by_status.completed` in `model_usage.json`.
The supervisor warns when completed requests are missing native intervals. Managed
settings or an abrupt process exit can prevent the CLI from exporting its final spans.
