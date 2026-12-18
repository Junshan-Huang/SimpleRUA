"""Index measured host intervals. No task-clock subtraction or target-time estimates."""
import json
import os
from functools import partial
from tempfile import NamedTemporaryFile

from simple_rua.agents import HARNESSES


def lines(path):
    with path.open() as f:
        for line in f:
            yield json.loads(line)


def session_events(trace, emit):
    """The robot bridge serializes tool calls. Batch actions share a call ID."""
    active = {}
    call = None
    for event in sorted(lines(trace / "session.jsonl"), key=lambda e: e["mono_ns"]):
        kind, t = event["event"], event["mono_ns"]
        data = event.get("data", {})
        step, tick = data.get("step"), event.get("tick")
        if kind == "agent.start":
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
            active[call] = emit("tool", t, None, name=event["tool"], call=call)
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
            obs = partial(emit, call=event["id"], name=event["image"], tick=event["sampled_tick"])
            obs("camera.wait", event["requested_ns"], event["copied_ns"])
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
        if kind in ("motion", "plan", "retreat", "waypoint", "camera.pause"):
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

    with NamedTemporaryFile(dir=path.parent) as tmp:
        with pq.ParquetWriter(tmp, schema, compression="zstd", write_page_checksum=True,
                              column_encoding={k:"DELTA_BINARY_PACKED" for k in ("id","start_ns","end_ns")},
                              use_dictionary=["kind","name","outcome","pid"]) as writer:
            session_events(trace, emit)
            adapter = HARNESSES.get(inv["agent"])
            if adapter and (trace / adapter.trace_name).exists():
                for kind, name, key, a, b in adapter.host_events(trace):
                    emit(kind, a, b, name=name, native_id=key)
            flush()
            previous = 0
            for i, frame in enumerate(lines(frames)):
                if frame["frame"] != i or (i and frame["tick"] <= previous):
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
