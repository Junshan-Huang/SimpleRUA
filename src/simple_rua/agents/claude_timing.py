"""Claude Code logical requests. Keep OTLP time separate from stdout receipts."""
import json

from .base import ModelRequest


def attributes(record):
    return {a["key"]: next(iter(a["value"].values())) for a in record.get("attributes", [])
            if a.get("value")}


def select(packet):
    """Persist only request identifiers, timing and status. Never persist raw OTLP data."""
    for resource in packet.get("resourceSpans", []):
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                if span["name"] != "claude_code.llm_request":
                    continue
                attrs = attributes(span)
                failed = (span.get("status", {}).get("code") in (2, "STATUS_CODE_ERROR")
                          or attrs.get("success") in (False, "false"))
                attempts = [int(e["timeUnixNano"]) for e in span.get("events", [])
                            if e["name"] == "gen_ai.request.attempt"]
                yield dict(span=span["spanId"], trace=span["traceId"],
                           id=attrs.get("request_id") or attrs.get("gen_ai.response.id"),
                           start=int(span["startTimeUnixNano"]), end=int(span["endTimeUnixNano"]),
                           model=attrs.get("model"), failed=failed, attempts=attempts,
                           attempt=attrs.get("attempt"), ttft_ms=attrs.get("ttft_ms"),
                           first_content_ms=attrs.get("first_content_ms"))
    # Cancelled and broken streams can carry estimated token counts. The
    # per-attempt API log exposes this distinction even when the span does not.
    for resource in packet.get("resourceLogs", []):
        for scope in resource["scopeLogs"]:
            for record in scope["logRecords"]:
                attrs = attributes(record)
                if attrs.get("event.name") not in ("api_request", "api_error"):
                    continue
                status = "failed" if attrs["event.name"] == "api_error" else attrs.get("request_status")
                if status in ("cancelled", "failed") and attrs.get("request_id"):
                    yield dict(id=attrs["request_id"], status=status, at=int(record["timeUnixNano"]))


def requests(trace, messages):
    """Join by provider request ID only. Never infer dispatch from tokens or receipt times."""
    by_id = {}
    for record in messages:
        if record["id"] in by_id:
            raise ValueError("Duplicate Claude request ID")
        by_id[record["id"]] = record
    path = trace / "claude-timing.jsonl"
    spans, failures = {}, {}
    if path.exists():
        with path.open() as stream:
            for line in stream:
                batch = json.loads(line)
                offset = batch["mono_ns"] - batch["wall_ns"]
                for row in batch["records"]:
                    if "span" not in row:
                        failures[row["id"]] = row["status"], row["at"] + offset
                        continue
                    key = row["id"] or f'{row["trace"]}/{row["span"]}'
                    if key in spans and spans[key][0] != row:
                        raise ValueError(f"Conflicting Claude spans for {key}")
                    spans.setdefault(key, (row, offset))

    for key, (row, offset) in spans.items():
        # A span with no matching stream may be a background request or a
        # response cut off before the assistant emitted a provider ID.
        record = by_id.setdefault(key, dict(id=key, points={}, status="unlinked_span"))
        record.update(start_ns=row["start"] + offset, end_ns=row["end"] + offset,
                      timing_source="claude_code.llm_request")
        record.setdefault("model", row["model"])
        for i, stamp in enumerate(row["attempts"], 1):
            record["points"][f"attempt_{i}"] = stamp + offset
        if row["attempt"] is not None:
            record["attempts"] = int(row["attempt"])
        if row["ttft_ms"] is not None:
            record["ttft_ms"] = int(row["ttft_ms"])
        if row["failed"]:
            record["status"] = "failed"
    for key, (status, stamp) in failures.items():
        record = by_id.setdefault(key, dict(id=key, points={}))
        record["status"] = status
        record["points"][status] = stamp

    def order(record):
        return record["start_ns"] if "start_ns" in record else min(record["points"].values())

    for record in sorted(by_id.values(), key=order):
        yield ModelRequest(**record)
