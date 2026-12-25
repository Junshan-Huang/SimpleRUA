"""Follow a run while it is being recorded. Reads its files and never writes or signals anything."""
import json
import os
import re
import select
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path

from .export import clocks, layout
from .index import activity, session
from simple_rua.recording.clock import task_clock

FOREVER = 1 << 40  # Frames and milliseconds. Events of a running episode have no known end.
STALLED = 3  # Seconds without a new video frame before the page stops claiming to be live.


def recording_file(path):
    """Only read regular files inside the run, including for the growing MP4 and JSON logs."""
    if path.resolve() != path or not path.is_file():
        raise FileNotFoundError(path)
    return path


class Tail:
    """New complete lines of a growing JSONL file."""

    def __init__(self, path):
        self.path, self.offset = path, 0

    def read(self):
        try:
            with recording_file(self.path).open("rb") as f:
                f.seek(self.offset)
                data = f.read()
        except FileNotFoundError:
            return []
        data = data[:data.rfind(b"\n") + 1]
        rows = [json.loads(line) for line in data.splitlines()]
        self.offset += len(data)
        return rows


class Live:
    """One run. The page asks for the video time it shows, so pixels and text always agree."""

    def __init__(self, run):
        self.run, self.lock = Path(run).resolve(), threading.Lock()
        self.frames, self.events, self.metrics = (Tail(run / name) for name in (
            "video/frames.jsonl", "trace/session.jsonl", "trace/metrics.jsonl"))
        self.first, self.pts_us, self.stale = None, 0, True
        self.log = []
        # Only the live edge is playable. Avoid laying out an entire hour of per-frame scores
        # every time a new reading arrives.
        self.gap, self.reports = deque(maxlen=600), deque(maxlen=600)
        self.manifest = self.result = self.data = None
        self.items = []
        self.init, self.fragments, self.scanned, self.moof = 0, [], 0, None

    def refresh(self):
        if self.result is None:
            # Check for the result first. It is written after the last line of every other file.
            result = self.load("result.json")
            for sample in self.frames.read():
                self.first = self.first or sample
                self.pts_us = sample["pts_us"]
                if "gap_mm" in sample:
                    self.gap.append([round(sample["pts_us"] / 1000), max(0, round(sample["gap_mm"], 1))])
            for report in self.metrics.read():
                payload = {k: report[k] for k in ("success", "metrics", "terminated", "reason")}
                if not self.reports or payload != {k: self.reports[-1][k] for k in payload}:
                    self.reports.append(dict(ms=round(report["task_s"] * 1000), **payload))
                    self.stale = True
            events = self.events.read()
            self.log += events
            self.result = result
            self.stale = self.stale or bool(events or result)
        self.manifest = self.manifest or self.load("trace/invocation.json")
        if self.first and self.manifest and self.stale:
            try:
                self.rebuild()
                self.stale = False
            except (KeyError, ValueError):
                pass  # Two threads write the log. Related lines can be one refresh apart.

    def load(self, name):
        try:
            return json.loads(recording_file(self.run / name).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):  # Not there yet, or half written.
            return None

    def rebuild(self):
        events = sorted((dict(e) for e in self.log), key=lambda e: e["mono_ns"])
        task_ns, pauses = task_clock(events, self.first["mono_ns"])
        calls, notes, views = session(self.run / "trace", None, events, task_ns)
        motions, _ = activity(events, calls, views, task_ns)
        views.sort(key=lambda v: v["ms"])
        data = dict(
            run=self.run.name, agent=self.manifest.get("agent", ""),
            start=self.first["wall_ns"] // 1_000_000, fps=self.first["fps"],
            goal=self.manifest["goal"], instruction=self.manifest["instruction"], calls=calls, notes=notes,
            views=views, motions=motions, pauses=pauses, gap=self.gap, evaluations=self.reports,
            duration=FOREVER, complete=False)
        count = end = FOREVER
        if self.result:
            fps = data["fps"]
            data.update(duration=round(self.pts_us / 1000 + 1000 / fps),
                        complete=self.result["status"] in ("finished", "environment_terminated"))
            count = (data["duration"] * fps + 999) // 1000
            end = count + 1
        self.items = layout(data, count, end, live=True)
        self.data = data

    def state(self, ms=None):
        """Everything on the page at one video time, by default the latest."""
        with self.lock:
            self.refresh()
            if self.data is None or self.stale:
                return dict(run=self.run.name, tag="WAIT", items=[], ended=False)
            fps = self.data["fps"]
            last = self.pts_us * fps // 1_000_000
            n = last if ms is None else min(last, ms * fps // 1000)
            if self.result:
                # The browser jumps straight to the final frame on END. A short run's
                # dedicated server may be gone by the time the next poll would arrive.
                n = (self.data["duration"] * fps + 999) // 1000
            items = [i for i in self.items if i["a"] <= n < i["b"]]
            items += clocks(self.data, n + 1, n + 1, [n], live=True)
            view = next(v["file"] for v in reversed(self.data["views"]) if v["ms"] * fps <= n * 1000)
            stalled = time.time() - self.frames.path.stat().st_mtime > STALLED
            return dict(run=self.run.name, items=items, view=view, ended=self.result is not None,
                        duration=self.data["duration"] if self.result else None,
                        goal="goal.png" if self.data["goal"] else None,
                        height=180 if self.data["goal"] and self.data["instruction"] else 240,
                        tag="END" if self.result else "WAIT" if stalled else "LIVE")

    def media(self, after):
        """The MP4 header for after=None, else the complete fragments that follow a fragment number.

        On joining or falling behind, include some history so the decoder has a keyframe.
        The recorder emits one keyframe per second and fragments at most every 200 ms
        between keyframes.
        """
        with self.lock, recording_file(self.run / "video/scene.mp4").open("rb") as f:
            size = f.seek(0, 2)
            while self.scanned + 8 <= size:
                f.seek(self.scanned)
                length, kind = struct.unpack(">I4s", f.read(8))
                if length < 8 or self.scanned + length > size:
                    break
                if kind == b"moof":
                    self.moof = self.scanned
                self.scanned += length
                if kind == b"moov":
                    self.init = self.scanned
                elif kind == b"mdat" and self.moof is not None:
                    self.fragments.append((self.moof, self.scanned))
                    self.moof = None
            if after is None:
                f.seek(0)
                return f.read(self.init), -1
            newest = len(self.fragments) - 1
            begin = max(after + 1, newest - 7)
            if begin > newest:
                return b"", after
            f.seek(self.fragments[begin][0])
            return f.read(self.fragments[newest][1] - self.fragments[begin][0]), newest


class Follower:
    """Follow the pinned run for --live, or the newest run in a replay library."""

    def __init__(self, library, run=None):
        self.library, self.lock = library, threading.Lock()
        self.live = Live(run) if run else None
        self.checked = float("inf") if run else -1.

    def latest(self):
        with self.lock:
            if time.monotonic() - self.checked > .5:
                started = []
                for run in self.library.iterdir():
                    if re.fullmatch(r"[\w-]+", run.name) and not run.is_symlink():
                        try:  # Written once, with the first camera frame.
                            manifest = recording_file(run / "trace/invocation.json")
                            started.append((manifest.stat().st_mtime_ns, run))
                        except OSError:
                            continue
                run = max(started, default=(0, None))[1]
                if run is None:
                    self.live = None
                elif self.live is None or self.live.run != run:
                    self.live = Live(run)
                self.checked = time.monotonic()
            return self.live

    def get(self, path, query):
        """Return content, MIME type and an optional next fragment number, or None for 404."""
        live = self.latest()
        if path == "state":
            if live is None:
                return json.dumps(dict(run=None, tag="WAIT", items=[], ended=False)).encode(), "application/json", None
            # The page may still show the previous run.
            ms = int(query["ms"]) if (query.get("run") == live.run.name
                                      and re.fullmatch(r"[0-9]{1,12}", query.get("ms", ""))) else None
            return json.dumps(live.state(ms), ensure_ascii=False).encode(), "application/json", None
        run, _, name = path.partition("/")
        if live is None or run != live.run.name:
            return None
        if name == "init.mp4":
            return live.media(None)[0], "video/mp4", None
        if match := re.fullmatch(r"media/(-1|[0-9]{1,12})", name):
            data, after = live.media(int(match[1]))
            return data, "video/mp4", after
        if re.fullmatch(r"(start|goal|step-\d+|look-\d+)\.png", name):
            file = live.run / "obs" / name
        elif re.fullmatch(r"view-\d+\.png", name):
            file = live.run / "trace" / name
        else:
            return None
        return recording_file(file).read_bytes(), "image/png", None


def _read_line_timeout(stream, timeout):
    if os.name != "nt":
        if not select.select([stream], [], [], timeout)[0]:
            return ""
        return stream.readline()
    result = []
    reader = threading.Thread(target=lambda: result.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return result[0] if result else ""


@contextmanager
def viewer(run):
    """Serve the live page from a separate, low-priority process, so that it cannot delay the robot."""
    env = dict(PYTHONPATH=str(Path(__file__).parents[2]), LANG="C.UTF-8")
    kwargs = {}
    if os.name == "nt":
        for key in ("SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP"):
            if key in os.environ:
                env[key] = os.environ[key]
        env["PYTHONUTF8"] = "1"
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, "-BP", "-m", "simple_rua.replay.live", str(run.resolve()), str(os.getpid())],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, env=env, **kwargs)
    try:
        line = _read_line_timeout(proc.stdout, 5)
        if not line:
            raise RuntimeError("Live viewer failed to start")
        print(line.strip(), flush=True)
        yield line.strip()
    finally:
        proc.stdout.close()
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    from .server import serve
    if hasattr(os, "nice"):
        os.nice(10)
    run = Path(sys.argv[1])
    serve(8765, run.parent, owner=int(sys.argv[2]), run=run)
