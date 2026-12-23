"""Audit optional model evidence independently of the task clock and score."""
import argparse
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path

from .capture import write_line


def totals(samples):
    """Only sum counters present in every sample. Missing is different from zero."""
    if not samples:
        return {}
    common = set.intersection(*(set(row) for row in samples))
    return {k: sum(row[k] for row in samples) for k in sorted(common)}


def summarize(records, turns):
    if len({r.id for r in records}) != len(records):
        raise ValueError("Duplicate model request ID")
    complete = [r for r in records if r.status == "completed"]
    fields = {"input_tokens", "output_tokens"}
    measured = totals([r.usage for r in complete])
    native = totals(turns)
    compared = sorted(measured.keys() & native.keys())
    delta = {k: measured[k] - native[k] for k in compared}
    if not records:
        status = "unavailable"
    elif len(complete) != len(records) or not fields <= measured.keys():
        status = "partial"
    elif any(delta.values()):
        status = "mismatch"
    elif fields <= delta.keys():
        status = "verified"
    else:
        status = "unverified"
    timed = [r for r in complete if r.start_ns is not None and r.end_ns is not None]
    return dict(status=status, by_status=dict(Counter(r.status for r in records)),
                timed=len(timed), timing_sources=dict(Counter(r.timing_source or "unknown" for r in timed)),
                with_sampling=sum("sampling_start" in r.points and "sampling_end" in r.points for r in complete),
                with_usage=sum(fields <= r.usage.keys() for r in complete),
                with_output_delta=sum("text" in r.points or "arguments" in r.points for r in complete),
                completed_totals=measured, native_turns=len(turns), native_totals=native,
                completed_minus_native=delta)


def export_requests(adapter, trace, dest, pid=None):
    records = list(adapter.model_requests(trace))
    summary = summarize(records, list(adapter.native_usage(trace)))
    with (dest / "model_requests.jsonl").open("x") as stream:
        for record in records:
            write_line(stream, dict(pid=pid, **asdict(record)))
    with (dest / "model_usage.json").open("x") as stream:
        write_line(stream, summary)
    return summary


def main():
    from simple_rua.agents import HARNESSES
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("output", type=Path, help="A new directory for the reconstructed evidence")
    args = parser.parse_args()
    trace = args.run / "trace"
    inv = json.loads((trace / "invocation.json").read_text())
    args.output.mkdir(parents=True)
    summary = export_requests(HARNESSES[inv["agent"]], trace, args.output)
    print(json.dumps(summary, indent=2))
    if summary["status"] != "verified":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
