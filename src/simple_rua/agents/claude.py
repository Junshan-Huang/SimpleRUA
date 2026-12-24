import base64
from getpass import getuser
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

from .base import Harness, Launch, Opening, stream_json_events, stream_json_submitted


class Claude(Harness):
    name = "claude"
    efforts = ("low", "medium", "high", "xhigh", "max")
    session_env = ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY")
    events = staticmethod(stream_json_events)
    submitted = staticmethod(stream_json_submitted)

    def instrument(self, launch):
        from simple_rua.recording.otlp import collector
        from .claude_timing import select
        url = self.stack.enter_context(collector(self.out / "trace/claude-timing.jsonl", select))
        launch.env.update(CLAUDE_CODE_ENABLE_TELEMETRY="1", CLAUDE_CODE_ENHANCED_TELEMETRY_BETA="1",
                          OTEL_METRICS_EXPORTER="none", OTEL_TRACES_EXPORTER="otlp", OTEL_LOGS_EXPORTER="otlp",
                          OTEL_EXPORTER_OTLP_PROTOCOL="http/json",
                          OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=url+"/traces",
                          OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=url+"/logs",
                          OTEL_TRACES_EXPORT_INTERVAL="100", OTEL_LOGS_EXPORT_INTERVAL="100")
        # The ordinary assistant envelope only contains the initial usage snapshot.
        launch.argv.append("--include-partial-messages")
        return launch

    @staticmethod
    def counters(usage):
        fields = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
        values = {k: usage[k] for k in fields if usage.get(k) is not None}
        thinking = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
        if thinking is not None:
            values["thinking_tokens"] = thinking
        return values

    @classmethod
    def model_requests(cls, trace):
        from .claude_timing import requests
        return requests(trace, cls.messages(trace))

    @classmethod
    def messages(cls, trace):
        # Join stream events to assistant blocks by message ID, without guessing
        # a dispatch time or attributing a cut-off turn to the previous request.
        records = {}
        pending, unassigned = [], []
        deltas = {"text_delta": ("text", "text"), "input_json_delta": ("arguments", "partial_json"),
                  "thinking_delta": ("thinking", "thinking")}
        with (trace / cls.trace_name).open() as stream:
            for line in stream:
                row = json.loads(line)
                native, stamp = row["event"], row["mono_ns"]
                if (native.get("type") == "system" and native.get("subtype") == "status"
                        and native.get("status") == "requesting"):
                    pending.append(stamp)
                    continue
                if native.get("type") == "stream_event":
                    event = native["event"]
                    kind = event["type"]
                    if kind not in ("message_start", "message_delta", "message_stop", "content_block_delta"):
                        continue
                    msg = event.get("message", {})
                    key = native.get("api_message_id") or msg.get("id")
                elif native.get("type") == "assistant":
                    msg = native["message"]
                    key = msg.get("id") or native.get("request_id")
                    kind = "failed" if native.get("is_api_error_message") else "assistant"
                else:
                    continue
                if not key:
                    continue
                if key not in records:
                    points = {"receipt": stamp}
                    # The single-session status is an outer CLI marker. It has
                    # no request ID, so never use it if the ordering is ambiguous.
                    if not native.get("parent_tool_use_id"):
                        if len(pending) == 1:
                            points["sampling_start"] = pending[0]
                        else:
                            unassigned.extend(pending)
                        pending.clear()
                    records[key] = dict(id=key, points=points, usage={})
                record = records[key]
                if native.get("request_id"):
                    record["id"] = native["request_id"]
                if kind in ("message_stop", "failed") and "sampling_start" in record["points"]:
                    record["points"]["sampling_end"] = stamp
                if native.get("ttft_ms") is not None:
                    record["ttft_ms"] = int(native["ttft_ms"])
                if kind == "message_stop":
                    record["points"]["stop"] = stamp
                    if "delta" in record["points"] and "input_tokens" in record["usage"]:
                        record["status"] = "completed"
                elif kind == "failed":
                    record["points"]["failed"] = stamp
                    record["status"] = "failed"
                elif kind == "content_block_delta":
                    delta = event["delta"]
                    name, field = deltas.get(delta["type"], (None, None))
                    if name and delta.get(field):
                        record["points"].setdefault(name, stamp)
                elif kind == "message_delta":
                    # Usage deltas are cumulative. Never sum snapshots for a single message.
                    values = cls.counters(event.get("usage") or {})
                    if values:
                        record["usage"].update(values)
                        record["points"]["usage"] = stamp
                        if "output_tokens" in values:
                            record["points"]["delta"] = stamp
                else:
                    if msg.get("model"):
                        record["model"] = msg["model"]
                    values = cls.counters(msg.get("usage") or {})
                    if values and "delta" not in record["points"]:
                        # Preserve legacy snapshots for investigation only. They
                        # cannot qualify as completed without a cumulative delta.
                        record["usage"].update(values)
                        record["points"]["usage"] = stamp
        yield from records.values()
        for stamp in unassigned + pending:
            yield dict(id=f"requesting-{stamp}", points={"sampling_start": stamp})

    @classmethod
    def native_usage(cls, trace):
        with (trace / cls.trace_name).open() as stream:
            for line in stream:
                native = json.loads(line)["event"]
                if native.get("type") == "result" and native.get("usage"):
                    yield cls.counters(native["usage"])

    def link_keychain(self, env):
        """macOS keeps the login in the keychain under HOME, and names the entry after an
        explicit CLAUDE_CONFIG_DIR. Set that only if the user did. Never copy credentials."""
        env["USER"] = getuser()
        if "CLAUDE_CONFIG_DIR" in os.environ:
            env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
        link = self.home / "Library/Keychains"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(Path.home() / "Library/Keychains")
        self.stack.callback(link.unlink, missing_ok=True)

    def prepare(self, opening: Opening) -> Launch:
        env = self.environment()
        test_url = self.test_url
        env.update(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1",
                   ENABLE_TOOL_SEARCH="false")
        # --bare ignores the Claude Code subscription login. Keep the workspace
        # isolated and point only the real CLI at its existing account directory.
        mode = "--restricted"
        if test_url:
            env.update(ANTHROPIC_BASE_URL=test_url, ANTHROPIC_API_KEY="local-fixture")
        elif os.environ.get("ANTHROPIC_API_KEY"):
            mode = "--bare"
            env["ANTHROPIC_API_KEY"] = os.environ["ANTHROPIC_API_KEY"]
        elif sys.platform == "darwin":
            self.link_keychain(env)
        else:
            env["CLAUDE_CONFIG_DIR"] = os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home()/".claude"))
        session = str(uuid4())
        argv = ["claude", mode, "-p", "--session-id", session, "--verbose", "--model", self.model, "--output-format", "stream-json",
                "--disable-slash-commands", "--no-session-persistence", "--strict-mcp-config",
                "--settings", '{"disableAllHooks":true,"autoMemoryEnabled":false,"claudeMdExcludes":["**/CLAUDE.md","**/CLAUDE.local.md","**/.claude/rules/**"]}',
                "--setting-sources", "", "--tools", "", "--mcp-config", self.mcp_config(opening),
                "--allowedTools", "mcp__robot", "--permission-mode", "dontAsk", "--input-format", "stream-json"]
        if self.effort:
            argv.extend(["--effort", self.effort])
        content = [dict(type="text", text=opening.prompt(attachments=True))]
        for path in opening.images:
            png = (self.out / "work" / path).read_bytes()
            content.append(dict(type="image", source=dict(type="base64", media_type="image/png",
                                                          data=base64.b64encode(png).decode("ascii"))))
        message = dict(type="user", message=dict(role="user", content=content),
                       session_id=session, parent_tool_use_id=None)
        stdin = self.out / "trace/input.jsonl"
        stdin.write_text(json.dumps(message) + "\n")
        return Launch(argv, env, "attachments", stdin)
