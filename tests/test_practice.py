"""Practice scoring: same checks as the paid judges, separate label, no client."""
import json
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest

from eval_harness import practice
from eval_harness.claude_judge import is_claude_model
from eval_harness.openai_judge import JudgePacket, encode, evidence_catalog
from test_full_flow import flow_setup  # noqa: F401  (fixture)


def packet(**trace):
    return JudgePacket(case_id="C", trial_id="T", agent_id="A2", target_version="v",
                       sources=dict(context=dict(srs="첫 줄\n" + "둘째 줄 " * 60), artifact=dict(tc="19도 확인"),
                                    trace=dict(checkpoints_and_attempts=trace)),
                       rubric=[dict(criterion_id=c, objective="목적", pass_condition="조건") for c in ("X-1", "X-2")],
                       code_checks=[dict(rule="HIDDEN.RULE", status="FAIL", reason="비밀 결과")])


def answer(stored, **change):
    numbered, _, fingerprint = evidence_catalog(stored)
    ref = numbered["artifact"]["tc"][0]
    return dict(packet_sha256=fingerprint, limitations=[], judgments=[
        dict(criterion_id=c, verdict="PASS", reason="확인함", evidence_ids=[ref]) for c in ("X-1", "X-2")]) | change


def exported(tmp_path):
    source = packet(**{"checkpoint2.json": dict(status="PASS", message="P1 판정"),
                       "a/agent3_grounding_review.json": dict(verdict="SUPPORTED"), "plan.json": dict(kept="남김")})
    practice.export({"q": source}, tmp_path / "ask", tmp_path / "keep")
    return source, (tmp_path / "ask/q/question.md").read_text(encoding="utf-8"), tmp_path / "keep/q.json"


def score(tmp_path, stored, value):
    path = tmp_path / "answer.json"
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return practice.read_answer(stored, path)


def test_question_hides_p1_reviews_and_code_results_and_keeps_the_source(tmp_path):
    source, text, _ = exported(tmp_path)
    assert "남김" in text and practice.WITHHELD in text
    assert not any(word in text for word in ("P1 판정", "SUPPORTED", "HIDDEN.RULE", "비밀 결과"))
    assert source.sources["trace"]["checkpoints_and_attempts"]["checkpoint2.json"]["message"] == "P1 판정"
    assert source.sources["context"]["srs"] in text


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "gpt-6.1-sol"])
def test_a_paid_judge_does_not_see_p1_reviews_either(model):
    from eval_harness import judges
    source = packet(**{"checkpoint2.json": dict(message="P1 판정"), "agent3_grounding_review.json": dict(verdict="SUPPORTED")})
    request = judges.preview(source, model)["request"]
    sent = (request.get("messages") or request["input"])[-1]["content"]
    assert practice.WITHHELD in sent and not any(word in sent for word in ("P1 판정", "SUPPORTED"))
    assert source.sources["trace"]["checkpoints_and_attempts"]["checkpoint2.json"]["message"] == "P1 판정"


def test_readable_text_is_the_same_json():
    value = dict(a=[dict(b="가" * 90, c=None)] * 5, d=[], e=False, f="짧은\n글")
    assert "\n" in practice.readable(value) and json.loads(practice.readable(value)) == json.loads(encode(value))


def expand(node, by_id):
    """Undo share_repeats using only what the grader can see."""
    if isinstance(node, dict) and "same_as" in node:
        return by_id[node["same_as"]]
    if isinstance(node, list) and len(node) == 2 and isinstance(node[0], str) and node[0][:1] == "E" and node[0][1:].isdigit():
        value = by_id[node[1]["same_as"]] if isinstance(node[1], dict) and "same_as" in node[1] else node[1]
        by_id[node[0]] = value
        return value
    if isinstance(node, dict):
        value = {k: expand(v, by_id) for k, v in node.items()}
    elif isinstance(node, list):
        value = [expand(v, by_id) for v in node]
    else:
        return node
    ids = numbers(node)
    if len(ids) > 1:
        by_id.setdefault(f"{ids[0]}~{ids[-1]}", value)
    return value


def numbers(node):
    if isinstance(node, dict) and "same_as" in node:
        return node["ids"].split("~")
    if isinstance(node, list) and len(node) == 2 and isinstance(node[0], str) and node[0][:1] == "E" and node[0][1:].isdigit():
        return [node[0]]
    if isinstance(node, (dict, list)):
        return [i for v in (node.values() if isinstance(node, dict) else node) for i in numbers(v)]
    return []


def test_repeats_are_written_once_and_nothing_is_lost():
    step = dict(action="그룹 창에서 장비 두 대를 고르고 저장한다. " * 3, target="group.save", empty=[], blank="")
    sources = dict(artifact=dict(a=[step, dict(step), dict(step, target="group.close")], one=[step["action"]],
                                 wrong=dict(step, action=step["action"] + "26")),
                   context=dict(srs=step["action"], n=1))
    stored = packet().model_copy(update=dict(sources=sources))
    numbered, catalog, _ = evidence_catalog(stored)
    shared = practice.share_repeats(numbered)
    assert expand(shared, {}) == sources
    assert encode(shared).count(step["action"]) == 2  # once itself, once inside the changed one
    assert shared["artifact"]["a"][1]["ids"] and shared["context"]["srs"][0] in catalog
    assert expand(practice.share_repeats(evidence_catalog(packet())[0]), {}) == packet().sources


def test_only_an_oversized_payload_shares_repeats(monkeypatch):
    from eval_harness import openai_judge
    steps = [dict(action="장비를 고르고 저장한다. " * 20) for _ in range(5)]
    stored = packet().model_copy(update=dict(sources=dict(artifact=steps)))
    _, plain, catalog, _, size = openai_judge.judge_payload(stored, "m")
    assert plain["sources"] == evidence_catalog(stored)[0] and "repeat_note" not in plain
    before = practice.question(stored)
    monkeypatch.setattr(openai_judge, "MAX_JUDGE_PAYLOAD_BYTES", size - 1)
    _, shared, same_catalog, _, smaller = openai_judge.judge_payload(stored, "m")
    assert smaller < size and shared["repeat_note"] and same_catalog == catalog
    assert expand(shared["sources"], {}) == stored.sources
    assert practice.question(stored) == before  # never shared twice


def test_answer_is_marked_practice_and_never_routes_to_a_paid_judge(tmp_path):
    _, _, stored = exported(tmp_path)
    good = answer(JudgePacket.model_validate(json.loads(stored.read_text(encoding="utf-8"))))
    result = score(tmp_path, stored, good)
    assert (result["status"], result["kind"], result["official"]) == ("COMPLETED", "PRACTICE", False)
    assert result["judge"] == "연습(Claude Code)" and not is_claude_model(result["judge"])
    assert result["judgments"][0]["evidence"][0]["quote"] == "19도 확인"


@pytest.mark.parametrize("change,code", [
    (dict(packet_sha256="0" * 64), "EVIDENCE_PACKET_MISMATCH"),
    (dict(judgments=[]), "CRITERION_SET_MISMATCH"),
    (dict(judgments=[dict(criterion_id=c, verdict="PASS", reason="확인함", evidence_ids=["E999"])
                     for c in ("X-1", "X-2")]), "UNKNOWN_EVIDENCE_ID"),
    ("not json", "JSONDecodeError")])
def test_wrong_answer_is_an_error_without_a_score(tmp_path, change, code):
    _, _, stored = exported(tmp_path)
    good = answer(JudgePacket.model_validate(json.loads(stored.read_text(encoding="utf-8"))))
    result = score(tmp_path, stored, change if isinstance(change, str) else good | change)
    assert result["status"] == "ERROR" and result["error"]["code"] == code
    assert result["judgments"] == [] and "scoring" not in result


def part(*items):
    return dict(status="COMPLETED", judgments=[dict(criterion_id="A3-01", verdict=v, reason=v, **more) for v, more in items])


@pytest.mark.parametrize("a,b,verdict,score", [
    (("PASS", dict(score=5)), ("PASS", dict(score=4)), "PASS", 4),
    (("PASS", dict(score=5)), ("FAIL", dict(score=2)), "FAIL", 2),
    (("PASS", dict(score=5)), ("REVIEW", {}), "REVIEW", None),
    (("NOT_APPLICABLE", {}), ("PASS", dict(score=5)), "PASS", 5)])
def test_parts_keep_the_lowest_score(a, b, verdict, score):
    (only,) = practice.lowest([part(a), part(b)])
    assert (only["verdict"], only.get("score")) == (verdict, score)


def test_parts_need_every_answer():
    with pytest.raises(ValueError):
        practice.lowest([part(("PASS", dict(score=5))), dict(status="ERROR", judgments=[])])
    with pytest.raises(ValueError):
        practice.lowest([part(("PASS", dict(score=5))), part()])


def test_module_has_no_network_client():
    text = Path(practice.__file__).read_text(encoding="utf-8")
    assert not any(word in text for word in ("base_url", "api_key", "import openai", "import anthropic", "http"))


# A tiny P1: Agent 1 and Agent 2 each ask their model once and save the final file.
STUB_EXECUTION = '''
class _Agent:
    def __init__(self, *, model=None, client=None):
        self.model, self.client = model, client
class OpenAIAgent1(_Agent): pass
class OpenAIAgent2(_Agent): pass
class OpenAIAgent3(_Agent): pass
class OpenAIGroundingReviewer(_Agent): pass
def load_approved_regression_catalog(root): return [], {}
'''
STUB_PIPELINE = '''
import json
from pathlib import Path
from pydantic import BaseModel
import qa_pipeline_execution as execution
class Out(BaseModel):
    summary: str
def _stage(args, number, name):
    out = getattr(execution, f"OpenAIAgent{number}")(model=args.model).client.responses.parse(
        model=args.model, store=False, input=[{"role": "user", "content": "P1 질문 " + str(number)}], text_format=Out)
    run = Path(args.runs_root) / args.run_id
    run.mkdir(parents=True, exist_ok=True)
    (run / "srs_snapshot.md").write_text("기준", encoding="utf-8")
    (run / name).write_text(json.dumps(dict(run_id=args.run_id, summary=out.output_parsed.summary)), encoding="utf-8")
    return 0
def run_agent1(args): return _stage(args, 1, "agent1_change_analysis.json")
def run_agent2(args): return _stage(args, 2, "agent2_test_design.json") or 2
def run_agent3(args): return 0
def run_pipeline(args): return run_agent1(args) or run_agent2(args)
'''


def grade(folder):
    return grade_text((folder / "question.md").read_text(encoding="utf-8"))


def grade_text(text):
    ids = sorted(set(re.findall(r'"criterion_id":"([A-Z0-9-]+)"', text)))
    sha = re.search(r'"packet_sha256":"([0-9a-f]{64})"', text)[1]
    return dict(packet_sha256=sha, limitations=[], judgments=[dict(
        criterion_id=c, verdict="REVIEW", reason="확인할 자료 부족", evidence_ids=["E1"], score=None) for c in ids])


@pytest.mark.parametrize("agent2_too_large", [False, True])
def test_live_practice_flow_judges_agent1_while_p1_is_still_running(flow_setup, monkeypatch, agent2_too_large):
    from eval_harness import full_flow
    from eval_harness.full_flow import FlowSpec, make_preview, run_flow
    from eval_harness.openai_judge import MAX_JUDGE_PAYLOAD_BYTES
    if agent2_too_large:
        collect = full_flow.collect_packets
        def oversized(*args):
            packets = collect(*args)
            if "A2" in packets:
                packets["A2"].sources["trace"]["probe"] = "x" * MAX_JUDGE_PAYLOAD_BYTES
            return packets
        monkeypatch.setattr(full_flow, "collect_packets", oversized)
    target, config, spec, output = flow_setup
    (target / "src/qa_pipeline_execution.py").write_text(STUB_EXECUTION, encoding="utf-8")
    (target / "src/qa_pipeline_orchestrator.py").write_text(STUB_PIPELINE, encoding="utf-8")
    for args in (["add", "."], ["-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-m", "stub"]):
        subprocess.run(["git", "-C", str(target), *args], check=True, capture_output=True)
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    spec = FlowSpec.model_validate(dict(spec.model_dump(), judge_model="practice", trial_timeout_seconds=60,
                                        generation_model="claude-code-bridge"))
    order, done = [], threading.Event()

    def answer_everything():
        while not done.wait(0.2):
            for path in sorted(output.glob("FLOW-*/practice/trial-1/*/question.md")):
                name = path.parent.name
                if name in order or (name == "p1-002" and "p2-A1" not in order):
                    continue  # Agent 2 stays unanswered until Agent 1 has been judged
                value = grade(path.parent) if name.startswith("p2") else dict(summary=name)
                (path.parent / "answer.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
                order.append(name)

    helper = threading.Thread(target=answer_everything)
    helper.start()
    try:
        root = run_flow(target, spec, config, output, make_preview(target, spec, config)["approval_sha256"])
    finally:
        done.set()
        helper.join()
    result = json.loads((root / "result.json").read_text(encoding="utf-8"))
    row = result["trials"][0]
    assert (result["mode"], result["api_request_attempts"], result["generation_attempts"]) == ("PRACTICE", 0, 2)
    if agent2_too_large:
        # FLOW-20261225-055813-a479d4: one oversized packet erased grades that were already given.
        assert order == ["p1-001", "p2-A1", "p1-002"] and result["stop_reason"] == "JUDGE_PREFLIGHT_FAILED"
        assert (row["judges"]["A1"]["status"], row["judges"]["A2"]["status"]) == ("COMPLETED", "ERROR")
        return
    assert order == ["p1-001", "p2-A1", "p1-002", "p2-A2"]
    assert {k: (v["status"], v["official"]) for k, v in row["judges"].items()} == {
        "A1": ("COMPLETED", False), "A2": ("COMPLETED", False)}


def test_practice_flow_never_mixes_with_a_paid_side():
    from eval_harness import judges
    from eval_harness.full_flow import FlowSpec
    base = dict(case_id="T", request="r.json", oracle="o.json")
    for pair in (("claude-code-bridge", "gpt-x"), ("gpt-x", "practice")):
        with pytest.raises(ValueError):
            FlowSpec(**base, generation_model=pair[0], judge_model=pair[1])
    with pytest.raises(ValueError):
        judges.evaluate(packet(), "practice", "0" * 64, Path("unused"))


def test_wrong_p1_answer_waits_for_a_corrected_file(tmp_path):
    from pydantic import BaseModel

    class Out(BaseModel):
        n: int
    folder = tmp_path / "p1-001"

    def reply():
        while not (folder / "question.md").exists():
            time.sleep(0.05)
        (folder / "answer.json").write_text('{"n":"글자"}', encoding="utf-8")
        while not (folder / "problem.txt").exists():
            time.sleep(0.05)
        (folder / "answer.json").write_text('{"n":3}', encoding="utf-8")
    helper = threading.Thread(target=reply)
    helper.start()
    response = practice.FileClient(tmp_path, 30).parse(text_format=Out, input=[dict(role="user", content="질문")], store=False)
    helper.join()
    assert response.output_parsed.n == 3 and response.usage is None
    with pytest.raises(TimeoutError):
        practice.ask(tmp_path / "none", "질문", json.loads, 0)


def test_resume_reuses_only_accepted_answers_to_identical_questions(tmp_path):
    from pydantic import BaseModel

    class Out(BaseModel):
        n: int
    old = tmp_path / "old/trial-1"
    (old / "p1-001").mkdir(parents=True)
    (old / "p1-001/answer.json").write_text('{"n":7}', encoding="utf-8")
    question = [dict(role="user", content="같은 질문")]
    text = "\n".join(["# 답 형식", "아래 형식에 맞는 JSON 하나만 답 파일에 쓰세요. 다른 글은 넣지 마세요.",
                      practice.readable(Out.model_json_schema()), "# user", "같은 질문"]) + "\n"
    (old / "p1-001/question.md").write_text(text, encoding="utf-8")
    call = lambda name, content: practice.FileClient(tmp_path / name, 1, tmp_path / "old").parse(
        text_format=Out, input=content)
    with pytest.raises(TimeoutError):
        call("not-accepted", question)
    (old / "p1-001/accepted.txt").write_text("ok", encoding="utf-8")
    assert call("same", question).output_parsed.n == 7
    assert (tmp_path / "same/p1-001/reused.txt").read_text(encoding="utf-8") == "p1-001"
    with pytest.raises(TimeoutError):
        call("other", [dict(role="user", content="다른 질문")])
