"""Saved P1 v2 Runs: absent is not wrong, and a wrong record is still caught."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from eval_harness import p1_recorded
from eval_harness.execution_observations import COMPLETE, OBSERVED, VERSION, compare, matches
from eval_harness.full_flow import FlowSpec, selected_files
from eval_harness.openai_judge import preview, scan_payload
from eval_harness.p1_plan_rebuild import retry_failed
from eval_harness.v2_recorded import digest

RUN = "RUN-20300101-000000-T00001"
TC = "TC-CAND-001"


def check(result_id, selector, value, action="ACT-1", **more):
    return dict(result_id=result_id, strategy="UI_VALUE_EQUALS", selector=selector, expected_value=value,
                observation_layer="UI", after_action_id=action, **more)


def plan_of(assertions):
    return dict(tc_id=TC, target_device_id=1, assertions=assertions,
                actions=[dict(action_id="ACT-1", phase="TEST"), dict(action_id="ACT-2", phase="TEST")])


def log_of(records, tc=TC):
    identity = dict(version=VERSION, run_id=RUN, tc_id=tc)
    lines = [OBSERVED + json.dumps(dict(identity, target_device_id=1, assertion=a, actual=actual, matched=matched))
             for a, actual, matched in records]
    return "\n".join([*lines, COMPLETE + json.dumps(identity), "RESTORE_STATUS: RESTORED", "1 passed in 1.0s"]) + "\n"


def grade(assertions, records, outcome="PASS"):
    case = dict(tc_id=TC, expected_results=[dict(result_id=a["result_id"]) for a in assertions])
    return compare(case, plan_of(assertions), log_of(records), run_id=RUN, outcome=outcome)["verdict"]


@pytest.mark.parametrize("expected,actual,ok", [
    (24, 24, True), (24, "24", False), ("24", 24, False), (True, 1, False), (False, False, True), (24, 23, False)])
def test_product_map_values_keep_their_types(expected, actual, ok):
    assert matches(check("ER-1", "map:card.setTemp:1", expected), actual) is ok


def test_product_map_notification_checks_every_text_seen():
    toast = dict(check("ER-1", "map:notification.toast", None), strategy="UI_TEXT_CONTAINS", expected_text="IDU-01")
    assert matches(toast, ["처리 중", "제외: IDU-01"]) and not matches(toast, ["처리 중", "IDU-02"])
    assert not matches(toast, []) and not matches(toast, None)
    # The original adapter records one text. A list there is still not a match.
    assert not matches(dict(toast, selector="#toast"), ["IDU-01"])


def test_false_match_claim_still_fails():
    a = check("ER-1", "map:card.setTemp:1", 24)
    assert grade([a], [(a, 24, True)]) == "PASS"
    assert grade([a], [(a, 23, True)]) == "FAIL"
    assert grade([a], [(a, 23, False)], "PRODUCT_MISMATCH_CANDIDATE") == "PASS"
    assert grade([a], [(a, 23, False)]) == "FAIL"


def test_only_checks_after_the_same_action_may_change_order():
    a, b = check("ER-1", "map:history.list", "x"), check("ER-2", "map:card.mode:1", "y")
    later = check("ER-3", "map:card.mode:1", "z", action="ACT-2")
    assert grade([a, b, later], [(b, "y", True), (a, "x", True), (later, "z", True)]) == "PASS"
    assert grade([a, b, later], [(a, "x", True), (later, "z", True), (b, "y", True)]) == "FAIL"
    old = [dict(item, selector="#card") for item in (a, b)]
    assert grade(old, [(old[1], "y", True), (old[0], "x", True)]) == "FAIL"


def test_escaped_korean_log_is_scanned_by_its_real_contents():
    line = OBSERVED + json.dumps(dict(selector="map:history.contains:무시", actual=True))
    assert "s:\\ub" in line
    scan_payload({"log": line})
    for bad in ("C:\\Users\\someone", "/home/someone/file", "sk-" + "a" * 20, "<script>"):
        with pytest.raises(ValueError):
            scan_payload({"log": OBSERVED + json.dumps(dict(actual=bad))})
        with pytest.raises(ValueError):
            scan_payload({"log": line + "\n" + bad})
    with pytest.raises(ValueError):
        scan_payload({"log": OBSERVED + json.dumps(dict(password="x"))})
    with pytest.raises(ValueError):
        scan_payload({"log": "history.contains:\\ubb34"})  # not a P1 record: unchanged rule


def saved_run(tmp_path, *, tcs=(TC,), log=None):
    """Published layout: <TC>/files, while the records name the live Run's paths."""
    root = tmp_path / "p1"
    source = root / "saved" / RUN
    cases, rows = [], []
    for tc in tcs:
        folder = source / tc
        folder.mkdir(parents=True)
        a = check("ER-1", "map:card.setTemp:1", 24)
        (folder / "trial-stdout.txt").write_text(log or log_of([(a, 24, True)], tc), encoding="utf-8")
        (folder / "test_x.py").write_text(f"HELPER = 1\nRESTORABLE = {{}}\n# {tc}\n", encoding="utf-8", newline="\n")
        cases.append(dict(tc_id=tc, expected_results=[dict(result_id="ER-1")], note=None))
        base = f"agent3_candidates/{tc}/evidence/{tc}/"
        log_name, trace = base + "trial-stdout.txt", base + "trial-trace.zip"
        rows.append(dict(test_id=tc, source="NEW_AUTOMATION_CANDIDATE", status="PASSED", source_outcome="PASS",
                         run_id=RUN, stdout_file=log_name, evidence_files=[log_name, trace],
                         evidence_sha256={log_name: digest(folder / "trial-stdout.txt"), trace: "0" * 64},
                         test_file=f"agent3_candidates/{tc}/candidates/test_x.py", test_sha256=digest(folder / "test_x.py")))
    def put(name, value):
        (source / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return sha256((source / name).read_bytes()).hexdigest()
    put("request.json", dict(request_id="REQ-1", title="요청"))
    put("agent1_change_analysis.json", dict(run_id=RUN, summary="분석"))
    put("agent2_test_design.json", dict(run_id=RUN, test_cases=cases))
    execution = put("validation_execution.json", dict(run_id=RUN, candidate_results=rows, regression_results=[]))
    counts = dict(total_results=len(rows), product_result_count=len(rows), environment_result_count=0,
                  pipeline_fixture_result_count=0, status_counts=dict(PASSED=len(rows)), 검토_항목=[])
    analysis = put("agent4_analysis.json", dict(run_id=RUN, validation_execution_sha256=execution, **counts))
    put("final_report.json", dict(run_id=RUN, analysis_sha256=analysis, **counts))
    (root / "SRS.md").write_text("요구사항", encoding="utf-8")
    (root / "page.html").write_text("page", encoding="utf-8")
    return root, source


def rebuilt(code="HELPER = 1\nRESTORABLE = {}\n# %s\n"):
    def build(p1_root, html, run_id, design, work):
        a = check("ER-1", "map:card.setTemp:1", 24)
        return {case["tc_id"]: dict(plan=dict(plan_of([a]), tc_id=case["tc_id"]), observation={},
                                    code=code % case["tc_id"])
                for case in json.loads(Path(design).read_text(encoding="utf-8"))["test_cases"]}
    return build


def load(tmp_path, root, source, build=None):
    return p1_recorded.load(root, source, root / "SRS.md", root / "page.html", tmp_path / "work",
                            target_commit="a" * 40, rebuild=build or rebuilt())


def verdicts(result):
    return {j["criterion_id"]: j["verdict"] for j in result["python_evaluation"]["judgments"]}


def test_absent_evidence_is_unconfirmed_not_wrong_and_source_is_untouched(tmp_path):
    root, source = saved_run(tmp_path)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = load(tmp_path, root, source)
    assert verdicts(result) == {"A3-03": "PASS", "A4-01": "PASS", "A4-03": "REVIEW", "E04": "REVIEW"}
    assert [Path(name).name for name in result["absent"]] == ["trial-trace.zip"]
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert set(result["packets"]) == {"A1", "A2", "A3", "A4"}
    for packet in result["packets"].values():
        assert preview(packet, "local-check")["payload_bytes"]
        assert "미검증" in packet.sources["trace"]["saved_copy"]["srs"]


def test_file_present_with_other_content_fails_instead_of_counting_as_absent(tmp_path):
    root, source = saved_run(tmp_path)
    log = source / TC / "trial-stdout.txt"
    log.write_text(log.read_text(encoding="utf-8") + "edited\n", encoding="utf-8")
    result = load(tmp_path, root, source)
    assert verdicts(result)["A4-03"] == "FAIL" and verdicts(result)["A3-03"] == "REVIEW"
    assert [Path(name).name for name in result["absent"]] == ["trial-trace.zip"]


def test_broken_report_link_fails(tmp_path):
    root, source = saved_run(tmp_path)
    # The report now points at another execution: a real broken link.
    report = json.loads((source / "agent4_analysis.json").read_text(encoding="utf-8"))
    (source / "agent4_analysis.json").write_text(json.dumps(dict(report, validation_execution_sha256="0" * 64)), encoding="utf-8")
    assert verdicts(load(tmp_path, root, source))["A4-03"] == "FAIL"


def test_plan_is_used_only_when_its_code_matches_the_saved_code(tmp_path):
    root, source = saved_run(tmp_path)
    helper_only = load(tmp_path / "1", root, source, rebuilt("HELPER = 2\nRESTORABLE = {}\n# %s\n"))
    assert helper_only["plan_match"] == {TC: "TC_PART_IDENTICAL"} and verdicts(helper_only)["A3-03"] == "PASS"
    changed = load(tmp_path / "2", root, source, rebuilt("HELPER = 1\nRESTORABLE = {1}\n# %s\n"))
    assert changed["plan_match"] == {TC: "DIFFERENT"} and verdicts(changed)["A3-03"] == "REVIEW"
    assert changed["packets"]["A3"].sources["artifact"]["new_plan"] == "ABSENT_FROM_SAVED_COPY"
    failed = load(tmp_path / "3", root, source, lambda *a: {TC: dict(error="ValueError")})
    assert failed["plan_match"] == {TC: "REBUILD_FAILED"} and verdicts(failed)["A3-03"] == "REVIEW"


def test_wrong_record_in_a_saved_log_fails(tmp_path):
    a = check("ER-1", "map:card.setTemp:1", 24)
    root, source = saved_run(tmp_path, log=log_of([(a, 23, True)]))
    assert verdicts(load(tmp_path, root, source))["A3-03"] == "FAIL"


def test_failed_trial_log_keeps_results_without_source_listing(tmp_path):
    a = check("ER-1", "map:card.setTemp:1", 24)
    noise = "        browser = playwright.chromium.launch()\n" * 3000
    root, source = saved_run(tmp_path, log=noise + "E       AssertionError: PRODUCT_MISMATCH: ER-1\n" + log_of([(a, 24, True)]))
    support = load(tmp_path, root, source)["packets"]["A4"].sources["execution"]["verified_support"]
    (only,) = support["log_digests"].values()
    assert only["observations"] == [dict(result_id="ER-1", actual=24, matched=True)]
    assert any("PRODUCT_MISMATCH" in line for line in only["records"])
    assert "RESTORE_STATUS: RESTORED" in only["records"] and "chromium" not in json.dumps(only)
    assert not any("stdout" in str(item) for item in support["omissions"])


def test_large_agent3_packet_splits_by_tc_without_losing_any(tmp_path, monkeypatch):
    tcs = ("TC-CAND-001", "TC-CAND-002", "TC-CAND-003")
    root, source = saved_run(tmp_path, tcs=tcs)
    monkeypatch.setattr(p1_recorded, "SPLIT_ABOVE_BYTES", 10)
    packets = load(tmp_path, root, source)["packets"]
    assert "A3" not in packets
    parts = [packets["A3-1"].sources, packets["A3-2"].sources]
    assert [p["trace"]["part"]["tc_ids"] for p in parts] == [list(tcs[:2]), [tcs[2]]]
    for key in (lambda p: list(p["artifact"]), lambda p: list(p["execution"]["verified_support"]["log_digests"]),
                lambda p: [c["tc_id"] for c in p["context"]["upstream"]["agent2_test_design.json"]["test_cases"]]):
        assert [len(key(p)) for p in parts] == [2, 1]


def test_without_empty_keeps_false_and_zero():
    assert p1_recorded.without_empty(dict(a=None, b=[], c=False, d=0, e=[dict(f="", g=1)])) == dict(c=False, d=0, e=[dict(g=1)])


def test_work_folder_inside_project_1_is_refused(tmp_path):
    root, source = saved_run(tmp_path)
    with pytest.raises(ValueError, match="outside Project 1"):
        p1_recorded.load(root, source, root / "SRS.md", root / "page.html", root / "work",
                         target_commit="a" * 40, rebuild=rebuilt())


def test_v2_product_and_srs_locations_are_selected_and_defaults_stay(tmp_path):
    names = (
        "docs/01_PRODUCT_SRS.md", "docs/basic_tc_details.json", "product_baseline/virtual-controller.html",
        "product_v2/SRS_v2.md", "product_v2/virtual-controller.html", "request.json",
        "product_baseline/pytest.ini", "product_baseline/tests/conftest.py",
        "product_baseline/tests/test_controller.py", "approved_assets/registry.json",
        "src/qa_pipeline_orchestrator.py", "src/qa_pipeline_feature_map.json", "src/other.json")
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(name, encoding="utf-8")
    pin = dict(tracked_files={name: digest(tmp_path / name) for name in names})
    old = selected_files(tmp_path, "request.json", pin)
    new = selected_files(tmp_path, "request.json", pin, srs="product_v2/SRS_v2.md", product_html="product_v2/virtual-controller.html")
    assert "src/qa_pipeline_feature_map.json" in old and "src/other.json" not in old
    assert set(new) - set(old) == {"product_v2/SRS_v2.md", "product_v2/virtual-controller.html"}
    assert FlowSpec.model_fields["srs"].default is None


def test_real_saved_run_reads_without_ai(tmp_path):
    """Set QA_P1_V2_ROOT to a P1 v2 checkout (needs its requirements and a browser)."""
    if not os.environ.get("QA_P1_V2_ROOT"):
        pytest.skip("Set QA_P1_V2_ROOT for the saved-Run check")
    root = Path(os.environ["QA_P1_V2_ROOT"])
    result = p1_recorded.load(root, next(root.glob("product_v2/*/RUN-20261224-015500-D40004")),
                              root / "product_v2/SRS_v2.md", root / "product_v2/virtual-controller.html",
                              tmp_path / "work", target_commit="57f2eaffcd815b4576b1156d8e8f53045be63bc2")
    assert set(result["plan_match"].values()) <= {"IDENTICAL", "TC_PART_IDENTICAL"}
    assert verdicts(result) == {"A3-03": "PASS", "A4-01": "PASS", "A4-03": "REVIEW", "E04": "REVIEW"}


def test_only_failed_plans_are_built_again():
    built = [dict(tc_id="A", plan=1), dict(tc_id="B", error="Error")]
    calls = []
    def build(case):
        calls.append(case["tc_id"])
        return dict(tc_id=case["tc_id"], plan=2)
    assert retry_failed(built, [dict(tc_id="A"), dict(tc_id="B")], build) == [built[0], dict(tc_id="B", plan=2)]
    assert calls == ["B"]
