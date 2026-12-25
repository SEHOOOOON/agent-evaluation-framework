"""rejudge-flow: re-judge a stored trial from evidence.zip (test doubles only)."""
from __future__ import annotations

import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from eval_harness import rejudge
from eval_harness.cli import main
from eval_harness.v2_recorded import read, write

from test_practice import grade
from test_full_flow import execute, flow_setup, worker_for  # noqa: F401  (fixture)


class FakeClient:
    """Fails the call so that no parsing contract is assumed; still counts as one attempt."""
    calls = 0

    class responses:
        @staticmethod
        def parse(**_):
            FakeClient.calls += 1
            raise TimeoutError("simulated")


@pytest.fixture
def stored(flow_setup):
    root, result = execute(flow_setup, worker_for())
    return root


def tree(path: Path):
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_preview_rebuilds_packets_without_calls_or_writes(stored, tmp_path):
    before = tree(stored)
    info = rejudge.make_preview(stored, 1, ["A4", "A3"])
    assert list(info["roles"]) == ["A3", "A4"]
    assert info["executable"] and info["maximum_api_attempts"] == 2
    assert all(r["status"] == "READY" and r["payload_bytes"] > 0 for r in info["roles"].values())
    # Same stored packets as the original run for the same code.
    original = read(stored / "trial-1" / "A3" / "preview.json")["approval_sha256"]
    assert info["roles"]["A3"]["approval_sha256"] == original
    assert tree(stored) == before
    assert rejudge.make_preview(stored, 1, ["A3", "A4"])["approval_sha256"] == info["approval_sha256"]
    assert rejudge.make_preview(stored, 1, ["A3"])["approval_sha256"] != info["approval_sha256"]


def test_tampered_archive_is_refused(stored):
    archive = stored / "trial-1" / "evidence.zip"
    with zipfile.ZipFile(archive, "a") as bundle:
        bundle.writestr("extra.txt", "x")
    with pytest.raises(ValueError, match="Evidence archive"):
        rejudge.make_preview(stored, 1, ["A3"])


def test_execute_requires_exact_approval_and_keeps_flow_untouched(stored, tmp_path):
    before = tree(stored)
    info = rejudge.make_preview(stored, 1, ["A3", "A4"])
    with pytest.raises(ValueError, match="approval"):
        rejudge.execute(stored, 1, ["A3", "A4"], "0" * 64, tmp_path / "out", client_factory=lambda: FakeClient())
    FakeClient.calls = 0
    out = rejudge.execute(stored, 1, ["A3", "A4"], info["approval_sha256"], tmp_path / "out",
                          client_factory=lambda: FakeClient())
    summary = read(out / "summary.json")
    # The first judge error stops the batch: no second call.
    assert FakeClient.calls == 1 and summary["status"] == "ERROR"
    assert list(summary["results"]) == ["A3"] and summary["original_scores_unchanged"]
    assert tree(stored) == before
    with pytest.raises(ValueError, match="inside"):
        rejudge.execute(stored, 1, ["A3"], rejudge.make_preview(stored, 1, ["A3"])["approval_sha256"], stored / "x",
                        client_factory=lambda: FakeClient())


def test_unknown_role_packet_is_reported(stored, monkeypatch):
    real = rejudge.collect_packets
    monkeypatch.setattr(rejudge, "collect_packets", lambda *a: {k: v for k, v in real(*a).items() if k != "A4"})
    info = rejudge.make_preview(stored, 1, ["A3", "A4"])
    assert info["roles"]["A4"]["status"] == "NOT_AVAILABLE" and not info["executable"]


def test_oversized_payload_is_blocked_not_trimmed(stored, monkeypatch):
    monkeypatch.setattr("eval_harness.openai_judge.MAX_JUDGE_PAYLOAD_BYTES", 10)
    info = rejudge.make_preview(stored, 1, ["A3"])
    assert info["roles"]["A3"]["status"] == "BLOCKED" and "too large" in info["roles"]["A3"]["reason"]
    assert not info["executable"]


def test_cli_preview_and_missing_approval(stored, capsys):
    assert main(["rejudge-flow", "--flow", str(stored), "--roles", "A3"]) == 0
    assert json.loads(capsys.readouterr().out)["roles"]["A3"]["status"] == "READY"
    assert main(["rejudge-flow", "--flow", str(stored), "--roles", "A3", "--execute"]) == 4


def test_practice_rejudge_continues_from_the_saved_run_without_calls(stored, tmp_path):
    info = rejudge.make_preview(stored, 1, ["A3"], "practice")
    assert info["maximum_api_attempts"] == 0
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(rejudge.execute, stored, 1, ["A3"], info["approval_sha256"], tmp_path / "out", "practice")
        while not (found := list((tmp_path / "out").glob("*/practice/p2-A3/question.md"))) and not job.done():
            time.sleep(0.1)
        if found:
            time.sleep(0.2)  # the question file is complete
            (found[0].parent / "answer.json").write_text(
                json.dumps(grade(found[0].parent), ensure_ascii=False), encoding="utf-8")
        summary = read(job.result() / "summary.json")
    assert summary["status"] == "COMPLETED" and summary["results"]["A3"]["status"] == "COMPLETED"


def test_oversized_agent3_is_judged_in_tc_groups_and_the_lowest_score_counts(flow_setup, tmp_path):
    """Twelve TCs do not fit one question; none may be cut, and one bad TC is a fault of the whole."""
    ids = [f"TC-CAND-{n:03d}" for n in range(1, 5)]

    def worker(work, config):
        outcome = worker_for()(work, config)
        run = work / "p1/runs" / config["run_id"]
        write(run / "agent2_test_design.json", {"test_cases": [{"tc_id": tc} for tc in ids], "제외된_정보_부족": []})
        for tc in ids:
            write(run / f"agent3_candidates/{tc}/agent3_automation_plan.json", {"tc_id": tc, "note": f"{tc} " * 14_000})
        return outcome

    root, result = execute(flow_setup, worker)
    assert result["stop_reason"] == "JUDGE_PREFLIGHT_FAILED"  # a paid judge still stops
    info = rejudge.make_preview(root, 1, ["A3"], "practice")
    assert info["executable"] and info["roles"]["A3"]["parts"] == 2
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(rejudge.execute, root, 1, ["A3"], info["approval_sha256"], tmp_path / "out", "practice")
        answered = {}
        while len(answered) < 2 and not job.done():
            time.sleep(0.2)
            for path in (tmp_path / "out").glob("*/practice/p2-A3-*/question.md"):
                if path.parent.name not in answered:
                    answered[path.parent.name] = path.read_text(encoding="utf-8")
                    value = grade(path.parent)
                    if path.parent.name.endswith("2"):
                        value["judgments"][0].update(verdict="FAIL", score=2)
                    (path.parent / "answer.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        out = job.result()
    for number, text in enumerate((answered["p2-A3-1"], answered["p2-A3-2"])):
        mine, other = (ids[:2], ids[2:]) if number == 0 else (ids[2:], ids[:2])
        assert all(f"{tc} {tc}" in text for tc in mine) and not any(f"{tc} {tc}" in text for tc in other)
        assert "다른 묶음에서 평가함" in text
    verdict = read(out / read(out / "summary.json")["results"]["A3"]["output"] / "result.json")
    assert [p["tc_ids"] for p in verdict["parts"]] == [ids[:2], ids[2:]]
    assert verdict["status"] == "COMPLETED" and verdict["assessment"] == "ISSUES_FOUND"
    assert (verdict["judgments"][0]["verdict"], verdict["judgments"][0]["score"]) == ("FAIL", 2)
