"""Practice scoring through files: write questions, read answers. No API client here.

The rubric, the evidence numbers and the answer checks are the ones the paid judges
use. Only the transport differs, so a practice result is marked as practice and is
never merged into an official score or average.
"""
import json
import re
from pathlib import Path

from .detailed_rubric import VERSION as RUBRIC_VERSION, score_summary
from .openai_judge import (SYSTEM, JudgePacket, JudgmentError, ReferencedResponse, encode, evidence_catalog,
                           judge_payload, resolve_references, scan_payload)
from .v2_recorded import read, write

VERSION = "practice-0.2"
JUDGE = "연습(Claude Code)"
WITHHELD = "P1이 스스로 검토한 결과라 이번 평가에서는 보여 주지 않음. 없는 것이 P1의 잘못은 아님"
LINE_ABOVE = 200
SAME_ABOVE = 60  # bytes; a shorter value costs about as much as the note that replaces it
SAME_NOTE = ('같은 내용이 다시 나오면 {"same_as":"E3"}처럼 처음 나온 근거 번호만 적었습니다. "E3~E7"은 E3부터 E7까지 전체와 '
             '같다는 뜻입니다. 빠진 내용이 아닙니다. ids는 이 자리의 근거 번호이고, 인용할 때는 이 자리의 번호를 쓰세요.')


def hide_p1_reviews(packet):
    """P1's own verdicts about its output would lead the grader."""
    packet = packet.model_copy(deep=True)
    saved = packet.sources.get("trace", {}).get("checkpoints_and_attempts", {})
    for name in saved:
        if Path(name).name.startswith("checkpoint") or "grounding_review" in name:
            saved[name] = WITHHELD
    return JudgePacket.model_validate(packet.model_dump())


def share_repeats(numbered):
    """Write a repeated value once and point to it. Every evidence number keeps its place."""
    first = {}

    def leaf(node):
        return isinstance(node, list) and len(node) == 2 and isinstance(node[0], str) and re.fullmatch(r"E\d+", node[0])

    def plain(node):
        """(value without numbers, numbers in order)"""
        if leaf(node):
            return node[1], [node[0]]
        if isinstance(node, (dict, list)):
            pairs = [(k, plain(v)) for k, v in (node.items() if isinstance(node, dict) else enumerate(node))]
            ids = [i for _, (_, found) in pairs for i in found]
            return ({k: v for k, (v, _) in pairs} if isinstance(node, dict) else [v for _, (v, _) in pairs]), ids
        return node, []

    def visit(node):
        value, ids = plain(node)
        text = encode(value)
        if ids and len(text.encode("utf-8")) > SAME_ABOVE:
            span = ids[0] if len(ids) == 1 else f"{ids[0]}~{ids[-1]}"
            # A single value and a group holding only that value must not be mixed up.
            key = (bool(leaf(node)), text)
            if key in first:
                same = {"same_as": first[key]}
                return [node[0], same] if leaf(node) else dict(same, ids=span)
            first[key] = span
        if leaf(node):
            return node
        if isinstance(node, dict):
            return {k: visit(v) for k, v in node.items()}
        return [visit(v) for v in node] if isinstance(node, list) else node

    return visit(numbered)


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
    payload = dict(payload, sources=share_repeats(payload["sources"]))
    return "\n".join([
        "# 지시", SYSTEM,
        "# 답 형식", "아래 형식에 맞는 JSON 하나만 답 파일에 쓰세요. 다른 글은 넣지 마세요.",
        encode(ReferencedResponse.model_json_schema()),
        "# 평가 입력", '줄바꿈이 있는 긴 글은 """ 사이에 원문 그대로 적었습니다.', SAME_NOTE, readable(payload), ""])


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
