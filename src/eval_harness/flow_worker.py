"""One bounded P1 trial in a fresh process; never approves or publishes assets."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib
import inspect
import json
import os
from pathlib import Path
import socket
import sys
from types import SimpleNamespace

from .openai_judge import encode, scan_payload
from .practice import FileClient
from .v2_recorded import digest, read, write

# The OpenAI SDK default, used when P1 names no limit of its own (see request_timeout).
# A 120 s cap cut off a full-size A2 design response (FLOW-20261015-104803-e84cbf).
GENERATION_TIMEOUT_SECONDS = 600
# A complete single-TC Agent 3 review was 251,361 bytes (FLOW-20261017-073532-43e9b8,
# 1,018 sources) and was blocked by the former 250,000 cap. P1 has no cap of its
# own: its ordinary Agent 2 rewrite (first input + previous design) was 529,466
# bytes (FLOW-20261226-062042-171ff7), so 500,000 stopped P1 for a reason that is
# not P1's. This only stops runaway requests; it is not the judge input bound
# (MAX_JUDGE_PAYLOAD_BYTES is separate). Content is never truncated to fit.
MAX_GENERATION_PAYLOAD_BYTES = 1_000_000


class MeteredResponses:
    def __init__(self, client, role, work, ledger, limit, seen, max_output_tokens=None, purpose="generation"):
        self.client, self.role, self.work = client, role, work
        self.ledger, self.limit, self.seen = ledger, limit, seen
        self.max_output_tokens = max_output_tokens
        self.purpose = purpose

    def persist(self):
        write(self.work / "call_ledger.json", self.ledger)

    def parse(self, **kwargs):
        if self.max_output_tokens is not None:  # P1 sends no cap of its own
            kwargs = dict(kwargs, max_output_tokens=self.max_output_tokens)
        if self.ledger.get("fatal"):
            raise RuntimeError("Further generation calls blocked")
        if len(self.ledger["attempts"]) >= self.limit:
            self.ledger["fatal"] = "GENERATION_BUDGET_EXHAUSTED"
            self.persist()
            raise RuntimeError("Generation budget exhausted before transmission")
        schema = kwargs["text_format"].model_json_schema()
        payload = {key: value for key, value in kwargs.items() if key != "text_format"}
        scan_payload(payload)
        if payload.get("store") is not False or payload.get("tools"):
            raise ValueError("Unsupported generation transmission")
        size = len(encode(payload).encode("utf-8"))
        if size > MAX_GENERATION_PAYLOAD_BYTES:
            # Not sent, not billed; record why so the stop is visible without replaying.
            self.ledger["fatal"] = "GENERATION_PAYLOAD_TOO_LARGE"
            self.ledger["blocked_before_send"] = dict(role=self.role, purpose=self.purpose, payload_bytes=size,
                                                      limit_bytes=MAX_GENERATION_PAYLOAD_BYTES)
            self.persist()
            raise ValueError("Generation payload too large")
        seq = len(self.ledger["attempts"]) + 1
        folder = self.work / "calls" / f"{seq:03d}"
        write(folder / "request.json", {"role": self.role, "purpose": self.purpose, "attempt": seq, "payload": payload})
        write(folder / "schema.json", schema)
        item = {"attempt": seq, "role": self.role, "purpose": self.purpose, "status": "STARTED",
                "request_sha256": digest(folder / "request.json"),
                "sdk_retries": 0, "server_completion": "UNKNOWN",
                "started_at": datetime.now(timezone.utc).isoformat()}
        self.ledger["attempts"].append(item)
        self.persist()
        try:
            response = self.client.responses.parse(**kwargs)
            # Billed even when the response is later rejected (incomplete, no
            # identity, no structured output), so keep usage before any check.
            usage = getattr(response, "usage", None)
            item["usage"] = usage.model_dump() if hasattr(usage, "model_dump") else None
            item["server_completion"] = getattr(response, "status", "UNKNOWN")
            if item["server_completion"] != "completed":
                raise ValueError("Generation response did not complete")
            rid = getattr(response, "id", None)
            item["response_id"] = rid
            item["request_id"] = getattr(response, "_request_id", None)
            if not rid or rid in self.seen:
                self.ledger["fatal"] = "MISSING_OR_DUPLICATE_RESPONSE_ID"
                raise ValueError("Response identity could not be verified")
            self.seen.add(rid)
            parsed = getattr(response, "output_parsed", None)
            if parsed is None:
                raise ValueError("Structured output missing")
            write(folder / "response.json", parsed.model_dump(mode="json", by_alias=True))
            item.update(status="RECEIVED", server_completion="completed",
                        response_sha256=digest(folder / "response.json"))
            return response
        except Exception as exc:
            item.update(status="ERROR", error_type=type(exc).__name__)
            self.ledger["fatal"] = self.ledger.get("fatal") or "GENERATION_RESPONSE_ERROR"
            # Do not propagate SDK bodies, credentials, or server error messages into P1.
            raise RuntimeError("Generation response failed; inspect call ledger") from None
        finally:
            item["finished_at"] = datetime.now(timezone.utc).isoformat()
            self.persist()


def request_timeout():
    """P1's own limit for one request, so P2 never ends an answer that P1 alone would wait for."""
    return getattr(sys.modules.get("qa_pipeline_io"), "MODEL_TIMEOUT_SECONDS", GENERATION_TIMEOUT_SECONDS)


def generation_client(key, work, ledger, *, transport=None):
    import httpx
    from openai import OpenAI
    def on_request(request):
        if str(request.url) != "https://api.openai.com/v1/responses":
            raise ValueError("Unexpected generation destination")
        if not ledger["attempts"]:
            raise ValueError("HTTP transmission without attempt reservation")
        ledger.setdefault("http_requests", []).append({
            "attempt": ledger["attempts"][-1]["attempt"],
            "role": ledger["attempts"][-1]["role"], "status": "SEND_ATTEMPT",
            "time": datetime.now(timezone.utc).isoformat()})
        write(work / "call_ledger.json", ledger)
    if transport is None:
        # An Agent 2 design can take over 10 minutes with nothing on the wire. The OpenAI SDK leaves
        # TCP keep-alive off (the Anthropic one turns it on), so a router could drop the connection.
        transport = httpx.HTTPTransport(trust_env=False, socket_options=[
            (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
            *((socket.IPPROTO_TCP, getattr(socket, name), 60)
              for name in ("TCP_KEEPIDLE", "TCP_KEEPINTVL") if hasattr(socket, name))])
    return OpenAI(api_key=key, base_url="https://api.openai.com/v1", max_retries=0,
                  timeout=request_timeout(),
                  http_client=httpx.Client(transport=transport, trust_env=False,
                                           follow_redirects=False, event_hooks={"request": [on_request]}))


def bind_model_clients(execution, client, work, ledger, config):
    """Inject all supported P1 clients before the first metered request."""
    names = ("OpenAIAgent1", "OpenAIAgent2", "OpenAIAgent3", "OpenAIGroundingReviewer")
    originals = {name: getattr(execution, name, None) for name in names}
    if any(cls is None or not {"model", "client"} <= set(inspect.signature(cls).parameters)
           for cls in originals.values()):
        raise ValueError("Unsupported P1 model client contract; no requests sent")
    seen = set(config["seen_response_ids"])

    def metered(role, purpose):
        return SimpleNamespace(responses=MeteredResponses(
            client, role, work, ledger, config["generation_limit"], seen,
            config["generation_max_output_tokens"], purpose=purpose))

    for role in ("A1", "A2", "A3"):
        original = originals["OpenAIAgent" + role[-1]]
        def factory(*, model=None, _class=original, _client=metered(role, "generation")):
            return _class(model=model, client=_client)
        setattr(execution, "OpenAIAgent" + role[-1], factory)

    class Reviewer:
        def __init__(self, *, model=None):
            self.model = model

        def review(self, payload):
            stages = {"AGENT1": "A1", "AGENT2": "A2", "AGENT3": "A3"}
            role = stages.get(payload.get("stage"))
            if role is None:
                raise ValueError("Unsupported grounding stage; no requests sent")
            return originals["OpenAIGroundingReviewer"](
                model=self.model, client=metered(role, "grounding")).review(payload)

    execution.OpenAIGroundingReviewer = Reviewer


def execute_trial(work: Path, config: dict, *, client=None):
    copy = work / "p1"
    if not copy.is_dir() or not (copy / "src/qa_pipeline_orchestrator.py").is_file():
        raise ValueError("Isolated target copy is missing")
    ledger = {"attempts": [], "fatal": None, "automatic_retries": 0}
    write(work / "call_ledger.json", ledger)
    # Product child processes must not inherit API or external reporting credentials.
    key = os.environ.pop("OPENAI_API_KEY", None)
    for name in list(os.environ):
        if name.startswith(("NOTION_", "SLACK_", "OPENAI_")):
            os.environ.pop(name, None)
    sys.path.insert(0, str(copy / "src"))
    os.chdir(copy)
    # Reuse P1's actual input reader, not another copy of its validation rules.
    # An incomplete runtime must fail before A1 spends any generation budget.
    try:
        execution = importlib.import_module("qa_pipeline_execution")
        pipeline = importlib.import_module("qa_pipeline_orchestrator")
        execution.load_approved_regression_catalog(copy / "approved_assets")
    except Exception as exc:
        ledger["fatal"] = "RUNTIME_INPUT_PREFLIGHT_FAILED"
        outcome = {"status": "ERROR", "reason": ledger["fatal"],
                   "error_type": type(exc).__name__, "stages": {}, "generation_by_role": {}}
        # Keep exception bodies/absolute paths out of shared result records.
        write(work / "runtime_input_preflight.json", {
            "status": "ERROR", "error_type": type(exc).__name__})
        write(work / "worker_result.json", outcome)
        write(work / "call_ledger.json", ledger)
        return outcome
    write(work / "runtime_input_preflight.json", {"status": "READY"})
    if client is None:
        if config.get("practice_folder"):
            client = FileClient(config["practice_folder"], config["trial_timeout_seconds"], config.get("practice_resume"))
        elif not key:
            raise ValueError("API key unavailable")
        else:
            client = generation_client(key, work, ledger)
    bind_model_clients(execution, client, work, ledger, config)
    stages = {}
    candidate_entries = []
    def wrap_stage(name, original):
        def invoke(args):
            if name == "agent3":
                candidate_entries.append({"tc_id": args.tc_id, "status": "STARTED"})
                if len(candidate_entries) > config["max_candidates"] or ledger["fatal"]:
                    candidate_entries[-1]["status"] = "BUDGET_BLOCKED"
                    ledger["fatal"] = ledger["fatal"] or "CANDIDATE_LIMIT"
                    write(work / "call_ledger.json", ledger)
                    stages[name] = 1
                    raise RuntimeError("Candidate execution budget blocked")
            code = original(args)
            stages[name] = max(stages.get(name, 0), code)
            if name == "agent3":
                candidate_entries[-1].update(status="FINISHED", exit_code=code)
            write(work / "stage_progress.json", dict(stages=stages, candidates=candidate_entries))
            return code
        return invoke
    for name in ("agent1", "agent2", "agent3"):
        setattr(pipeline, "run_" + name, wrap_stage(name, getattr(pipeline, "run_" + name)))
    run_id = config["run_id"]
    runs = copy / "runs"
    base = dict(run_id=run_id, runs_root=str(runs), model=config["generation_model"],
                approved_assets_root=str(copy / "approved_assets"),
                target_html=str(copy / (config.get("product_html") or "product_baseline/virtual-controller.html")),
                timeout=config["product_timeout_seconds"])
    outcome = {"status": "STARTED", "stages": stages, "candidates": candidate_entries}
    try:
        code = pipeline.run_pipeline(argparse.Namespace(
            **base, request=str(copy / config["request"]), srs=str(copy / (config.get("srs") or "docs/01_PRODUCT_SRS.md")),
            tc_id="AUTO"))
        if code != 0 or ledger["fatal"]:
            outcome.update(status="BLOCKED" if code == 2 and not ledger["fatal"] else "ERROR",
                           reason=ledger["fatal"] or "PIPELINE_STOP")
        else:
            # P1 v2's page folder has no copy of the baseline test; both pages use the same pinned file.
            code = execution.run_validation_execution(argparse.Namespace(
                **base, baseline_tests=str(copy / "product_baseline/tests/test_controller.py")))
            stages["execute"] = code
            if (runs / run_id / "validation_execution.json").is_file():
                a4code = pipeline.run_agent4(argparse.Namespace(
                    run_id=run_id, runs_root=str(runs), send=False))
                stages["agent4"] = a4code
                outcome.update(status="COMPLETED" if a4code == 0 else "BLOCKED" if a4code == 2 else "ERROR",
                               reason=None if a4code == 0 else "AGENT4_STOP")
            else:
                outcome.update(status="ERROR", reason="VALIDATION_OUTPUT_MISSING")
    except Exception as exc:
        outcome.update(status="ERROR", reason=type(exc).__name__)
    finally:
        outcome["generation_by_role"] = dict(Counter(x["role"] for x in ledger["attempts"]))
        write(work / "worker_result.json", outcome)
        write(work / "call_ledger.json", ledger)
    return outcome


def execute_agent2_repeat(work: Path, config: dict, *, client=None):
    """Run only P1 Agent 2 on an Agent 1 Run already placed in the copy (a2-repeat-1.0)."""
    copy = work / "p1"
    if not copy.is_dir() or not (copy / "src/qa_pipeline_orchestrator.py").is_file():
        raise ValueError("Isolated target copy is missing")
    ledger = {"attempts": [], "fatal": None, "automatic_retries": 0}
    write(work / "call_ledger.json", ledger)
    key = os.environ.pop("OPENAI_API_KEY", None)
    for name in list(os.environ):
        if name.startswith(("NOTION_", "SLACK_", "OPENAI_")):
            os.environ.pop(name, None)
    sys.path.insert(0, str(copy / "src"))
    os.chdir(copy)
    stages = {}
    outcome = {"status": "STARTED", "stages": stages}
    try:
        execution = importlib.import_module("qa_pipeline_execution")
        pipeline = importlib.import_module("qa_pipeline_orchestrator")
        execution.load_approved_regression_catalog(copy / "approved_assets")
        if client is None:
            if not key:
                raise ValueError("API key unavailable")
            client = generation_client(key, work, ledger)
        bind_model_clients(execution, client, work, ledger, config)
        code = pipeline.run_agent2(argparse.Namespace(
            run_id=config["run_id"], runs_root=str(copy / "runs"), model=config["generation_model"],
            approved_assets_root=str(copy / "approved_assets")))
        stages["agent2"] = code
        outcome.update(status="COMPLETED" if code == 0 and not ledger["fatal"] else "BLOCKED" if code == 2
                       else "ERROR", reason=ledger["fatal"] or (None if code == 0 else "AGENT2_STOP"))
    except Exception as exc:
        outcome.update(status="ERROR", reason=type(exc).__name__)
    finally:
        outcome["generation_by_role"] = dict(Counter(x["role"] for x in ledger["attempts"]))
        write(work / "worker_result.json", outcome)
        write(work / "call_ledger.json", ledger)
    return outcome


def main():
    path = Path(sys.argv[1]).resolve()
    config = read(path)
    if config.get("mode") == "AGENT2_REPEAT":
        execute_agent2_repeat(path.parent, config)
    else:
        execute_trial(path.parent, config)


if __name__ == "__main__":
    main()
