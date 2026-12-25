"""Practice scoring: same checks as the paid judges, separate label, no client."""
import json
from pathlib import Path

import pytest

from eval_harness import practice
from eval_harness.claude_judge import is_claude_model
from eval_harness.openai_judge import JudgePacket, encode, evidence_catalog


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
