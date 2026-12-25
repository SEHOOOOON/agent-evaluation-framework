"""Practice scoring through files: write questions, read answers. No API client here.

The rubric, the evidence numbers and the answer checks are the ones the paid judges
use. Only the transport differs, so a practice result is marked as practice and is
never merged into an official score or average.
"""
import json
from pathlib import Path

from .detailed_rubric import VERSION as RUBRIC_VERSION, score_summary
from .openai_judge import (SYSTEM, JudgePacket, JudgmentError, ReferencedResponse, encode, evidence_catalog,
                           judge_payload, resolve_references, scan_payload)
from .v2_recorded import read, write

VERSION = "practice-0.1"
JUDGE = "연습(Claude Code)"
WITHHELD = "P1이 스스로 검토한 결과라 이번 평가에서는 보여 주지 않음. 없는 것이 P1의 잘못은 아님"
LINE_ABOVE = 200


def hide_p1_reviews(packet):
    """P1's own verdicts about its output would lead the grader."""
    packet = packet.model_copy(deep=True)
    saved = packet.sources.get("trace", {}).get("checkpoints_and_attempts", {})
    for name in saved:
        if Path(name).name.startswith("checkpoint") or "grounding_review" in name:
            saved[name] = WITHHELD
    return JudgePacket.model_validate(packet.model_dump())


def readable(value):
    """The same JSON on many lines. A long text keeps its real line breaks."""
    if isinstance(value, str) and "\n" in value and len(value) > LINE_ABOVE:
        return '"""\n' + value + '\n"""'
    text = encode(value)
    if len(text) <= LINE_ABOVE or not isinstance(value, (dict, list)):
        return text
    if isinstance(value, dict):
        return "{" + ",\n".join(encode(k) + ":" + readable(v) for k, v in value.items()) + "}"
    return "[" + ",\n".join(readable(v) for v in value) + "]"


def question(packet):
    _, payload, _, _, _ = judge_payload(packet, "practice")
    return "\n".join([
        "# 지시", SYSTEM,
        "# 답 형식", "아래 형식에 맞는 JSON 하나만 답 파일에 쓰세요. 다른 글은 넣지 마세요.",
        encode(ReferencedResponse.model_json_schema()),
        "# 평가 입력", '줄바꿈이 있는 긴 글은 """ 사이에 원문 그대로 적었습니다.', readable(payload), ""])


def export(packets, questions, packet_store):
    """Questions and packets go to separate folders: a packet also holds code check results."""
    for name, packet in packets.items():
        packet = hide_p1_reviews(packet)
        text = question(packet)
        write(Path(packet_store) / f"{name}.json", packet.model_dump())
        folder = Path(questions) / name
        folder.mkdir(parents=True, exist_ok=False)
        (folder / "question.md").write_text(text, encoding="utf-8")


def read_answer(packet_file, answer_file):
    """A wrong answer file is an error without a score, never a guessed repair."""
    packet = JudgePacket.model_validate(read(Path(packet_file)))
    result = dict(kind="PRACTICE", official=False, judge=JUDGE, version=VERSION, rubric_version=RUBRIC_VERSION,
                  agent_id=packet.agent_id, packet_sha256=evidence_catalog(packet)[2], judgments=[])
    try:
        answer = json.loads(Path(answer_file).read_text(encoding="utf-8"))
        scan_payload(answer)
        parsed = resolve_references(packet, answer)
    except (OSError, ValueError) as exc:
        code = exc.diagnostic if isinstance(exc, JudgmentError) else {"code": type(exc).__name__}
        return dict(result, status="ERROR", error=code)
    judgments = [j.model_dump(exclude_none=True) for j in parsed.judgments]
    return dict(result, status="COMPLETED", judgments=judgments, limitations=parsed.limitations,
                scoring=score_summary(judgments))


def lowest(parts):
    """One output judged in parts: a fault in any part is a fault of the whole."""
    if any(part["status"] != "COMPLETED" for part in parts):
        raise ValueError("Every part needs a completed practice answer")
    order = {"FAIL": 0, "REVIEW": 1, "PASS": 2, "NOT_APPLICABLE": 3}
    rows = {}
    for part in parts:
        for item in part["judgments"]:
            rows.setdefault(item["criterion_id"], []).append(item)
    if any(len(items) != len(parts) for items in rows.values()):
        raise ValueError("Parts must answer the same criteria")
    return [min(items, key=lambda j: (order[j["verdict"]], j.get("score", 0))) for items in rows.values()]
