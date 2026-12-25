"""Command line entry point. Offline playback needs only the standard library."""
import argparse
import json
import shutil
import sys
from contextlib import closing
from importlib import import_module
from pathlib import Path

from .agents import HARNESSES


def factory(name, task):
    if name and ":" in name:
        module, function = name.split(":")
        return getattr(import_module(module), function)
    from simple_rua_envs import builtin
    return builtin(name, task)[1]


def check_agent(agent):
    """Probe the host without opening a station or starting a model."""
    import platform
    import socket
    import subprocess
    from tempfile import TemporaryDirectory

    from .tools import sandbox
    from .tools.bridge import endpoint

    print("Host", platform.system(), platform.machine(), platform.release())
    with TemporaryDirectory() as temp:
        root = Path(temp)
        for name in ("trace", "work", "obs"):
            (root / name).mkdir()
        with endpoint(root) as path, socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
            server.listen()
            with endpoint(root) as client_path, socket.socket(socket.AF_UNIX) as client:
                client.settimeout(2)
                client.connect(client_path)
                server.accept()[0].close()
        print("Control socket OK")
        if agent != "scripted":
            path = shutil.which(agent)
            if not path:
                raise RuntimeError(f"Missing {agent} on PATH")
            # A launcher script can outlive its platform binary.
            cli = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30)
            if cli.returncode:
                raise RuntimeError(f"{path} --version failed\n{(cli.stderr or cli.stdout).strip()}")
            print(agent, cli.stdout.strip())
            sandbox.check(root)
            print("Agent shell sandbox OK")


def check_ffmpeg():
    """The recording itself uses PyAV. Only the annotated MP4 needs these optional features."""
    import subprocess

    for option, name in (("-filters", "ass"), ("-encoders", "libx264")):
        listing = subprocess.check_output(["ffmpeg", "-hide_banner", "-v", "error", option], text=True)
        if name not in (word for line in listing.splitlines() for word in line.split()[1:2]):
            print(f"Warning: {shutil.which('ffmpeg')} lacks {name}. Runs and the web replay work, but the 2x MP4 "
                  "export will fail." + (" Homebrew has it in ffmpeg-full." if sys.platform == "darwin" else ""),
                  file=sys.stderr)


def main(argv=None, *, run_dir=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="simple-rua", description="Robot agent harness and replay")
    commands = parser.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="Check runtime and recording dependencies")
    doctor.add_argument("--env", help="Also load an environment factory")
    doctor.add_argument("--agent", choices=("scripted", *HARNESSES),
                        help="Check live control and the selected agent's host requirements without a model call")
    replay = commands.add_parser("replay", help="Serve recorded runs on localhost")
    replay.add_argument("--port", type=int, default=8765)
    replay.add_argument("--root", type=Path, default=Path("output"))
    export = commands.add_parser("export", help="Rebuild the English 2x replay")
    export.add_argument("run", type=Path)
    export.add_argument("--hide-context", action="store_true", help="Hide instructions and scores in the MP4")
    for command in ("render", "run"):
        cmd = commands.add_parser(command, help="Render task images" if command == "render" else "Run one episode")
        cmd.add_argument("task_id", nargs="?")
        cmd.add_argument("--task")
        cmd.add_argument("--env", help="Environment name or module:factory")
        cmd.add_argument("--config", type=json.loads, default={}, help="JSON object of environment options")
        cmd.add_argument("--gripper", help="Shortcut for a gripper environment option")
        cmd.add_argument("--output", type=Path, default=Path("output"))
    run = commands.choices["run"]
    run.add_argument("--agent", choices=["scripted", *HARNESSES], default="scripted")
    run.add_argument("--policy", help="Scripted MCP policy as module:function")
    run.add_argument("--model", help="Native CLI model ID")
    run.add_argument("--effort", help="Reasoning effort if the selected CLI supports it")
    run.add_argument("--detach", action="store_true", help="Keep running after this terminal closes")
    run.add_argument("--live", action="store_true", help="Serve a web page that shows this run as it happens")
    args = parser.parse_args(argv)
    if args.command == "replay":
        from .replay.server import serve
        args.root.mkdir(parents=True, exist_ok=True)
        return serve(args.port, args.root)
    if args.command == "export":
        from .replay.export import build
        return build(args.run, show_context=not args.hide_context)
    if args.command == "doctor":
        from importlib.metadata import PackageNotFoundError, version
        print("Python", sys.version.split()[0])
        for package in ("av", "numpy", "mcp", "Pillow"):
            try:
                print(package, version(package))
            except PackageNotFoundError:
                parser.error(f"Missing {package}. Install the run extra with python -m pip install '.[run]'")
        for program in ("ffmpeg", "ffprobe"):
            if not shutil.which(program):
                parser.error(f"Missing {program}")
        check_ffmpeg()
        for name in HARNESSES:
            print(name, "CLI (optional)", shutil.which(name))
        if args.agent:
            try:
                check_agent(args.agent)
            except (OSError, RuntimeError) as error:
                parser.error(str(error))
        if args.env:
            print("Environment factory", factory(args.env, None))
        return 0

    from .runner import EpisodeInterrupted, launch_detached, new_folder, run_episode, save_images
    if args.task and args.task_id:
        parser.error("Specify the task once")
    if not isinstance(args.config, dict):
        parser.error("--config requires a JSON object")
    if args.gripper:
        args.config["gripper"] = args.gripper
    task = args.task or args.task_id
    if args.command == "run":
        adapter = HARNESSES.get(args.agent)
        if adapter is None:
            if args.model or args.effort:
                parser.error("--model and --effort require a native agent")
        else:
            if args.policy:
                parser.error("--policy requires --agent scripted")
            try:
                adapter.options(args.model, args.effort)
            except ValueError as error:
                parser.error(str(error))
        if args.detach:
            argv.remove("--detach")
            return launch_detached(new_folder(args.output, task or args.env or "run"), argv,
                                   adapter.session_env if adapter else ())
    env = factory(args.env, task)(task, **args.config)
    if args.command == "render":
        with closing(env):
            save_images(env.spec, new_folder(args.output, env.spec.task_id))
        return 0
    try:
        run_episode(env, output=args.output, agent=args.agent, policy=args.policy, model=args.model,
                    effort=args.effort, run_dir=run_dir, live=args.live)
    except EpisodeInterrupted as exc:
        print(exc, file=sys.stderr)
        return 128 + exc.signum
    return 0


if __name__ == "__main__":
    sys.exit(main())
