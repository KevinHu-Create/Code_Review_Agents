"""Read-only summaries of recorded execution, without treating every check as HTTP."""
from collections import Counter
from datetime import datetime
from statistics import median


def summarize(trace):
    events = trace.get("events", [])
    failures = [e for e in events if e.get("status") == "error"]
    local = [e for e in failures if e.get("error", {}).get("message") == "provider_result_unrecoverable"]
    latencies = sorted(e["latency_ms"] for e in events
                       if e.get("status") == "success" and isinstance(e.get("latency_ms"), (int, float)))
    elapsed = None
    if trace.get("started_at") and trace.get("ended_at"):
        elapsed = (datetime.fromisoformat(trace["ended_at"].replace("Z", "+00:00")) -
                   datetime.fromisoformat(trace["started_at"].replace("Z", "+00:00"))).total_seconds()
    return {"domain": "trajectory", "status": trace.get("status"),
        "recorded_attempt_count": len(events),
        "successful_stage_count": sum(e.get("status") == "success" for e in events),
        "error_attempt_count": len(failures), "local_recovery_check_count": len(local),
        "stage_counts": dict(sorted(Counter(e.get("name", "unknown") for e in events).items())),
        "wall_seconds": elapsed,
        "successful_call_latency_ms": {"count": len(latencies),
            "min": min(latencies) if latencies else None,
            "median": median(latencies) if latencies else None,
            "max": max(latencies) if latencies else None},
        "remote_http_request_count": None,
        "errors": [{"type": kind, "message": message, "count": count}
                   for (kind, message), count in sorted(Counter(
                       (e.get("error", {}).get("type", "unknown"),
                        e.get("error", {}).get("message", "unknown")) for e in failures).items())],
        "reported_usage": {k: trace.get("aggregate", {}).get(k) for k in
                           ("input_tokens", "output_tokens", "total_tokens", "estimated_cost_usd")},
        "started_at": trace.get("started_at"), "ended_at": trace.get("ended_at"),
        "limitations": ["Local reconciliation is not a new remote HTTP request.",
            "Missing provider usage is not zero cost; recorded usage is not a complete bill.",
            "Operational success does not establish finding quality."]}
