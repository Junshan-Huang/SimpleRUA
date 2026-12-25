"""Index measured host intervals. No task-clock subtraction or target-time estimates."""
import json
import os
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from simple_rua.agents import HARNESSES


def lines(path):
    with path.open() as f:
        for line in f:
            yield json.loads(line)


def session(trace):
    """Read common events. Upgrade old traces through the registered adapter only."""
    rows = list(lines(trace / "session.jsonl"))
    inv = json.loads((trace / "invocation.json").read_text())
    if inv["metadata"].get("host_timing", 0) < 2 and not any(r["event"] == "agent.submitted" for r in rows):
        adapter = HARNESSES.get(inv["agent"])
        if adapter and (trace / adapter.trace_name).exists():
            for row in lines(trace / adapter.trace_name):
                if adapter.submitted(row["event"]):
                    rows.append(dict(event="agent.submitted", source=inv["agent"], mono_ns=row["mono_ns"]))
    return sorted(rows, key=lambda r: r["mono_ns"])


def session_events(trace, emit):
    """The robot bridge serializes tool calls. Batch actions share a call ID."""
    active = {}
    call = None
    for event in session(trace):
        kind, t = event["event"], event["mono_ns"]
        data = event.get("data", {})
        step, tick = data.get("step"), event.get("tick")
        if kind.startswith("motion.") and "call" in data:
            if call is not None and call != data["call"]:
                raise ValueError("Physics and bridge disagree on call ID")
            call = data["call"]
        if kind.startswith("target."):
            emit(kind, t, t, tick=tick, call=data.get("call"), step=step,
                 name=f'{data["end_ns"]/1e9:.4f} s', native_id=str(data["seq"]))
        elif kind == "command.return":
            emit("command.send", data["sent_ns"], data["received_ns"], name=data["tool"], call=data["call"])
            emit("command", data["received_ns"], t, name=data["tool"], call=data["call"], tick=tick,
                 outcome="error" if data["failed"] else "ok")
        elif kind == "agent.start":
            active["agent"] = emit("agent.session", t, None, name=event["source"])
        elif kind == "agent.spawned":
            active["agent"]["pid"] = event["pid"]
            emit("agent.launch", active["agent"]["start"], t, name=event["source"])
        elif kind == "agent.reaped":
            active["agent"].update(end=t, outcome=str(event["code"]))
            active["cleanup"] = emit("runner.tail", t, None)
        elif kind == "agent.exit":
            if "cleanup" in active:
                active.pop("cleanup").update(end=t, outcome=event["status"])
            elif "agent" in active:
                active.pop("agent").update(end=t, outcome=event["status"])
        elif kind == "tool.begin":
            if call is not None:
                raise ValueError("Concurrent bridge calls require explicit motion IDs")
            call = event["id"]
            rpc = None
            if "rpc_id" in event:
                rpc = f'{event["client_pid"]}/{event["rpc_id"]}'
                emit("mcp.send", event["sent_ns"], t, call=call, native_id=rpc, pid=event["client_pid"])
            active[call] = emit("tool", t, None, name=event["tool"], call=call, native_id=rpc)
        elif kind == "tool.end":
            key = event["id"]
            if key != call:
                raise ValueError(f"Mismatched tool ID {key}")
            active.pop(key).update(end=t, outcome="error" if "error" in event else "ok")
            for phase in ("shell", "validate"):
                if phase+"_start_ns" in event:
                    emit(phase, event[phase+"_start_ns"], event[phase+"_end_ns"], call=key)
            call = None
        elif kind == "motion.begin":
            motion = partial(emit, name=data["tool"], call=call, step=step, tick=tick)
            if "plan_start_ns" in data:
                motion("plan", data["plan_start_ns"], data["plan_end_ns"])
            active["motion"] = motion("motion", t, None)
        elif kind == "motion.end":
            active.pop("motion").update(end=t, outcome=data["motion"])
            if "retreat" in active:
                active.pop("retreat").update(end=t)
        elif kind == "motion.backtrack":
            active["retreat"] = emit("retreat", t, None, name=f'{data["force_n"]:.1f} N',
                                     call=call, tick=tick, step=step)
        elif kind == "motion.waypoint":
            emit("waypoint", t, t, name=str(data["index"]), call=call, tick=tick, step=step)
        elif kind == "observation":
            obs = partial(emit, call=event["id"], name=event["image"], tick=event["sampled_tick"],
                          step=event.get("step"), frame=event.get("frame"))
            obs("camera.wait", event["requested_ns"], event["copied_ns"])
            if event.get("checked_tick", event["sampled_tick"]) != event["sampled_tick"]:
                emit("camera.checked", event["checked_ns"], event["checked_ns"],
                     call=event["id"], tick=event["checked_tick"], pid=None)
            if "write_start_ns" in event:
                obs("camera.compress", event["copied_ns"], event["write_start_ns"])
                obs("camera.write", event["write_start_ns"], event["write_end_ns"])
                obs("camera.ready", event["write_end_ns"], event["write_end_ns"])
            else:
                obs("camera.png", event["copied_ns"], t)
        elif kind == "camera.pause":
            active["pause"] = emit("camera.pause", t, None, tick=tick)
        elif kind in ("camera.resume", "camera.stop", "camera.timeout"):
            active.pop("pause").update(end=t, outcome=kind.split(".")[1])
        else:
            emit(kind, t, t, name=event["source"], tick=tick, call=event.get("id"))


def frame_events(frame, previous_tick, emit):
    """A physics step is identified by the tick reached at the end of advance()."""
    tick, start = frame["tick"], frame["mono_ns"]
    host = frame.get("host")
    if not host:
        emit("camera.pipeline", start, frame["published_ns"], frame=frame["frame"], tick=tick)
        return
    stamps = [start, host["measured_ns"], host["received_ns"]]
    if frame["rendered"]:
        stamps.extend([host["render_start_ns"], host["render_end_ns"]])
    stamps.extend([host["evaluate_start_ns"], host["evaluate_end_ns"], host["publish_start_ns"],
                   frame["published_ns"], host["report_end_ns"], host["submit_ns"],
                   host["encode_start_ns"], host["encode_end_ns"]])
    if stamps != sorted(stamps):
        raise ValueError(f"Reversed pipeline timestamps at frame {frame['frame']}")
    if "cycles" in host:
        expected = tick-previous_tick+int(frame["frame"] > 0)
        if len(host["cycles"]) != expected:
            raise ValueError(f"Missing scheduling cycle at frame {frame['frame']}")
        for i, (a, due, awake, locked) in enumerate(host["cycles"], previous_tick+1):
            if not a <= awake <= locked <= start:
                raise ValueError("Invalid clock cycle")
            cycle = partial(emit, tick=min(i,tick), frame=frame["frame"] if i>tick else None,
                            pid=host["physics_pid"])
            if a < due:
                cycle("clock.sleep", a, min(due, awake))
            if awake > max(a, due):
                cycle("clock.wake", max(a, due), awake)
            cycle("clock.lock", awake, locked)
    for i, (a, b) in zip(range(previous_tick+1, tick+1), host["advances"], strict=True):
        if b > start:
            raise ValueError(f"Physics tick {i} follows its own sample")
        emit("physics", a, b, tick=i, pid=host["physics_pid"])
    sensor = partial(emit, frame=frame["frame"], tick=tick)
    sensor("sample", start, host["measured_ns"], pid=host["physics_pid"])
    main = partial(sensor, pid=host["pid"])
    main("transport", host["measured_ns"], host["received_ns"])
    if frame["rendered"]:
        main("render", host["render_start_ns"], host["render_end_ns"])
    if "pose_write_ns" in host:
        parts = [host[k] for k in ("evaluate_start_ns", "score_end_ns", "pose_write_ns",
                                   "pose_end_ns", "evaluate_end_ns")]
        if parts != sorted(parts):
            raise ValueError("Invalid score/write ordering")
        for kind, a, b in zip(("score","pose.pack","pose.write","score.return"), parts[:-1], parts[1:], strict=True):
            main(kind, a, b)
    else:
        main("evaluate", host["evaluate_start_ns"], host["evaluate_end_ns"])
    main("publish", host["publish_start_ns"], frame["published_ns"],
         name="new" if frame["rendered"] else "reuse")
    main("report", frame["published_ns"], host["report_end_ns"])
    if "blocked_ns" in host:
        main("encoder.wait", host["blocked_ns"], host["blocked_ns"]+frame["encoder_wait_ns"])
    main("encoder.queue", host["submit_ns"], host["encode_start_ns"])
    main("encode", host["encode_start_ns"], host["encode_end_ns"])


def write_host_events(run, path=None, *, extra=None, finish=None):
    """Export a bounded-memory index of H. Raw inputs remain available after export.

    An optional extra(frame, emit) can attach events at observed sample boundaries.
    Times passed to emit are absolute host monotonic ns. Null end denotes an open span.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    trace = run / "trace"
    path = path or trace / "host_events.parquet"
    inv = json.loads((trace / "invocation.json").read_text())
    frames = run / "video/frames.jsonl"
    with frames.open() as stream:
        first = json.loads(next(stream))
    zero = first["mono_ns"]
    schema = pa.schema([
        ("id", pa.int64()), ("kind", pa.string()), ("name", pa.string()),
        ("start_ns", pa.int64()), ("end_ns", pa.int64()), ("tick", pa.int64()),
        ("frame", pa.int32()), ("step", pa.int32()), ("call", pa.int32()),
        ("pid", pa.int64()), ("native_id", pa.string()), ("outcome", pa.string())
    ], metadata={b"format": b"simple-rua.host.v1", b"episode": run.name.encode(),
                 b"clock": b"monotonic_ns", b"origin_ns": str(zero).encode(),
                 b"wall_ns": str(first["wall_ns"]).encode()})
    host = first.get("host", {})
    batch = []
    total = 0

    def emit(kind, start, end, **links):
        item = dict(id=total+len(batch), kind=kind, start=start, end=end, **links)
        if kind in ("motion", "plan", "retreat", "waypoint", "camera.pause", "command"):
            item.setdefault("pid", host.get("physics_pid"))
        elif kind != "agent.session":
            item.setdefault("pid", host.get("pid"))
        batch.append(item)
        return item

    def flush():
        nonlocal total
        for row in batch:
            a, b = row.pop("start"), row.pop("end")
            if b is not None and b < a:
                raise ValueError(f"Negative host span {row['kind']} at {a}")
            row.update(start_ns=a-zero, end_ns=b-zero if b is not None else None)
        writer.write_table(pa.Table.from_pylist(batch, schema=schema))
        total += len(batch)
        batch.clear()

    with TemporaryDirectory(dir=path.parent) as directory, (Path(directory) / "staged.tmp").open("xb") as tmp:
        with pq.ParquetWriter(tmp, schema, compression="zstd", write_page_checksum=True,
                              column_encoding={k:"DELTA_BINARY_PACKED" for k in ("id","start_ns","end_ns")},
                              use_dictionary=["kind","name","outcome","pid"]) as writer:
            session_events(trace, emit)
            adapter = HARNESSES.get(inv["agent"])
            if adapter and (trace / adapter.trace_name).exists():
                for kind, name, key, a, b in adapter.host_events(trace):
                    emit(kind, a, b, name=name, native_id=key)
            model_path = trace / "model_requests.jsonl"
            if model_path.is_file():
                for row in lines(model_path):
                    span = partial(emit, native_id=row["id"], pid=row.get("pid"))
                    if row["start_ns"] is not None:
                        span("model.request", row["start_ns"], row["end_ns"], outcome=row.get("status"))
                    points = row["points"]
                    if "sampling_start" in points:
                        span("model.sampling", points["sampling_start"], points.get("sampling_end"))
                    for key, stamp in points.items():
                        if key not in ("sampling_start", "sampling_end"):
                            span("model."+key, stamp, stamp)
            flush()
            previous = 0
            for i, frame in enumerate(lines(frames)):
                if frame["frame"] != i or (i and (frame["tick"] < previous or
                        frame["tick"] == previous and not frame.get("terminal"))):
                    raise ValueError(f"Host timeline mismatch at frame {i}")
                if inv["metadata"].get("host_timing") and not frame.get("host"):
                    raise ValueError(f"Missing host timings at frame {i}")
                frame_events(frame, previous, emit)
                if extra:
                    extra(frame, emit)
                previous = frame["tick"]
                if len(batch) >= 16384:
                    flush()
            if finish:
                finish(emit)
            if batch:
                flush()
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        with pq.ParquetFile(tmp.name, page_checksum_verification=True) as check:
            if sum(len(b) for b in check.iter_batches()) != total:
                raise ValueError("Incomplete host event index")
        os.link(tmp.name, path)
    return path


def query_host(path, start_ns, end_ns, kinds=None):
    """Return intersecting events and their clipped union on H, excluding unknown ends.

    A point at the left edge is visible. The right edge belongs to the next window.
    Open intervals are candidates only; never assume they lasted until end_ns.
    """
    import pyarrow.parquet as pq

    if end_ns <= start_ns:
        raise ValueError("An H window must have positive length")
    selected = []
    with pq.ParquetFile(path, page_checksum_verification=True) as index:
        if index.schema_arrow.metadata[b"format"] != b"simple-rua.host.v1":
            raise ValueError("Unknown host index format")
        for batch in index.iter_batches():
            for event in batch.to_pylist():
                a, b = event["start_ns"], event["end_ns"]
                if kinds is not None and event["kind"] not in kinds:
                    continue
                if a < end_ns and (b is None or b > start_ns or a == b == start_ns):
                    selected.append(event)
    selected.sort(key=lambda r: (r["start_ns"], r["id"]))
    covered, edge = 0, start_ns
    for event in selected:
        if event["end_ns"] is None:
            continue
        stop = min(event["end_ns"], end_ns)
        covered += max(0, stop - max(edge, event["start_ns"]))
        edge = max(edge, stop)
    return selected, covered
