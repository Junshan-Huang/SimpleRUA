"""Configure a per-episode Codex CLI with only the selected robot tools."""
import json
import os
import sys
from dataclasses import replace

from simple_rua import PACKAGE
from simple_rua.system import host
from .base import Harness, Launch, Opening


def codex_command(out, spec, tools, initial, model=None, effort=None):
    opening = Opening(spec.instruction, spec.get_robot_spec(), tuple(sorted(tools)), initial,
                      "../obs/goal.png" if spec.goal is not None else None)
    return codex_argv(out, opening, model, effort)


def codex_argv(out, opening, model=None, effort=None):
    args = [*host.MCP_FLAGS, "-B", "-m", "simple_rua.tools.robot", str(out), *opening.tools]
    env = dict(PYTHONPATH=str(PACKAGE.parent), **host.MCP_ENV)
    env_fields = ", ".join(f"{key}={json.dumps(value)}" for key, value in env.items())
    server = (
        f'mcp_servers.robot={{command={json.dumps(sys.executable)}, args={json.dumps(args)}, '
        f'cwd={json.dumps(str(out))}, env={{{env_fields}}}, '
        'required=true, startup_timeout_sec=90, tool_timeout_sec=90, default_tools_approval_mode="approve"}'
    )
    options = ["--model", model] if model else []
    if effort:
        options.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
    images = [arg for path in opening.images for arg in ("--image", path)]
    return [
        "codex", "exec", *options, "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
        "--cd", str(out / "work"), "--sandbox", "read-only", "--disable", "shell_tool",
        "--disable", "shell_snapshot", "--disable", "goals",
        "--disable", "view_image", "--disable", "apps", "--disable", "plugins",
        "--disable", "multi_agent", "--disable", "image_generation",
        "-c", 'web_search="disabled"', "-c", 'approval_policy="never"', "-c", server,
        *images, "--output-last-message", str(out / "trace/result.txt"), opening.prompt(attachments=True),
    ]


def events(event):
    item = event.get("item", {})
    if event["type"] == "message":
        yield dict(event="message", text=event["text"])
    elif event["type"] == "item.completed" and item.get("type") == "agent_message":
        yield dict(event="message", text=item["text"], phase=item.get("phase"))
    elif event["type"] in {"error", "turn.failed"}:
        yield dict(event="agent.error", info=event)


class Codex(Harness):
    name = "codex"
    model_required = False
    efforts = ("low", "medium", "high", "xhigh")
    session_env = ("CODEX_HOME",)
    trace_name = "codex.jsonl"
    events = staticmethod(events)

    @staticmethod
    def submitted(event):
        item = event.get("item", {})
        return (event.get("type") == "item.completed" and item.get("type") == "agent_message"
                and item.get("phase") == "final_answer")

    def instrument(self, launch):
        from simple_rua.recording.otlp import collector
        from .codex_timing import select
        url = self.stack.enter_context(collector(self.out / "trace/codex-timing.jsonl", select))
        options = ["-c", "otel.log_user_prompt=false"]
        for option, path in (("exporter", "logs"), ("trace_exporter", "traces")):
            options.extend(["-c", f'otel.{option}={{otlp-http={{endpoint="{url}/{path}",protocol="json"}}}}'])
        return replace(launch, argv=[*launch.argv[:2], *options, *launch.argv[2:]])

    @classmethod
    def model_requests(cls, trace):
        from .codex_timing import requests
        return requests(trace)

    @classmethod
    def native_usage(cls, trace):
        from .codex_timing import COUNTS
        if (trace / cls.trace_name).exists():
            with (trace / cls.trace_name).open() as stream:
                for line in stream:
                    event = json.loads(line)["event"]
                    if event["type"] == "turn.completed" and event.get("usage"):
                        yield {k: event["usage"][k] for k in COUNTS.values() if k in event["usage"]}

    @classmethod
    def host_events(cls, trace):
        # Native item boundaries timestamped by the reader, not model inference spans.
        active = {}
        with (trace / cls.trace_name).open() as stream:
            for line in stream:
                row = json.loads(line)
                event, stamp = row["event"], row["mono_ns"]
                item = event.get("item", {})
                kind = {"tool_call": "cli.call", "mcp_tool_call": "cli.mcp"}.get(item.get("type"))
                if kind and event["type"] == "item.started":
                    active[item["id"]] = (kind, item["tool"], item["id"], stamp)
                elif kind and event["type"] == "item.completed":
                    start = active.pop(item["id"], None)
                    if start:
                        yield (*start, stamp)
        for start in active.values():
            yield (*start, None)

    def environment(self):
        pythonpath = os.pathsep.join(filter(None, [str(PACKAGE.parent), os.environ.get("PYTHONPATH")]))
        return dict(os.environ, PATH=self.cli_path, TMPDIR=str(self.out), PYTHONPATH=pythonpath)

    def prepare(self, opening: Opening) -> Launch:
        if self.test_url:
            raise ValueError("Codex does not use the local provider fixture")
        return Launch(codex_argv(self.out, opening, self.model, self.effort), self.environment(), "attachments")
