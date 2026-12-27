"""Pick the judge by model name: claude-* goes to the Claude judge, everything else to OpenAI.

Like the practice judge, a paid judge does not see what P1 concluded about its own output;
the collected packet keeps it.
"""
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import claude_judge, openai_judge
from .practice import JUDGE_MODEL as PRACTICE_MODEL, combine, hide_p1_reviews
from .v2_recorded import read, write


def _module(model):
    return claude_judge if claude_judge.is_claude_model(model) else openai_judge


def preview(packet, model):
    """A list holds the parts of one role (full_flow.judge_parts); one approval covers them all."""
    if isinstance(packet, list) and len(packet) == 1:
        packet = packet[0]
    if not isinstance(packet, list):
        return _module(model).preview(hide_p1_reviews(packet), model)
    parts = [preview(part, model) for part in packet]
    return dict(parts=parts, maximum_calls=sum(p["maximum_calls"] for p in parts),
                payload_bytes=max(p["payload_bytes"] for p in parts),
                payload_limit_bytes=parts[0]["payload_limit_bytes"],
                approval_sha256=sha256(openai_judge.encode([p["approval_sha256"] for p in parts]).encode("utf-8")).hexdigest())


def evaluate(packet, model, approval_sha256, output_root, *, client_factory=None):
    if model == PRACTICE_MODEL:
        raise ValueError("Practice answers come from files inside a full flow, never from a paid judge")
    if isinstance(packet, list) and len(packet) == 1:
        packet = packet[0]
    if not isinstance(packet, list):
        return _module(model).evaluate(hide_p1_reviews(packet), model, approval_sha256, output_root, client_factory=client_factory)
    info = preview(packet, model)
    if approval_sha256 != info["approval_sha256"]:
        raise ValueError("Approval must match the exact preview")
    results = []
    for number, (part, row) in enumerate(zip(packet, info["parts"]), 1):
        out = evaluate(part, model, row["approval_sha256"], Path(output_root) / f"part-{number}",
                       client_factory=client_factory)
        results.append(read(out / "result.json"))
        if results[-1]["status"] != "COMPLETED":
            break  # no further paid call after an error
    # Each call keeps its own full record under part-N; the merged one only adds up what was billed.
    merged = combine(packet, results)
    for key in ("response_id", "request_id", "stop_reason", "server_completion", "response_received",
                "structured_response_valid", "received_sha256", "response_diagnostic", "elapsed_seconds"):
        merged.pop(key, None)
    usage, costs = {}, [r.get("estimated_cost_usd") for r in results]
    for result in results:
        for key, value in (result.get("usage") or {}).items():
            usage[key] = usage.get(key, 0) + (value or 0)
    merged.update(
        sdk_parse_attempts=sum(r["sdk_parse_attempts"] for r in results),
        api_request_attempts=sum(r["api_request_attempts"] for r in results),
        attempts=[a for r in results for a in r.get("attempts") or [dict(response_id=r.get("response_id"), usage=r.get("usage"))]],
        usage=usage, estimated_cost_usd=None if None in costs else round(sum(costs), 4))
    out = Path(output_root) / ("JUDGE-" + uuid4().hex[:12])
    write(out / "result.json", merged)
    return out
