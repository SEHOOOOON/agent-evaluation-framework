"""Read a Run that P1 v2 already saved in its repository. Read-only, no model call.

The published copy differs from a live Run folder in two ways: files sit in a
shorter folder layout, and some files (trace, stderr, plan, call records) were left
out. Evidence is therefore located by content hash, never by a similar name, and
whatever is absent is reported as absent instead of being scored as a mistake.
"""
from collections import Counter
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

from .execution_observations import OBSERVED, compare, judgment
from .full_flow import collect_packets, local_checks, python_scores
from .openai_judge import JudgePacket, encode
from .v2_recorded import child, digest, execution_rows, read, write

VERSION = "p1-recorded-0.1"
# The part of a generated product-map test that comes from the TC. Everything
# before it is P1's shared helper code, which P1 may fix after a Run was saved.
TC_PART = "\nRESTORABLE ="
RECORD_LINE = re.compile(r"(?:CONTROLLER_|PRECONDITION|RESTOR|QA_ASSERTIONS_COMPLETE|QA_OUTPUT_TRUNCATED)[A-Z_]*:"
                         r"|E   |\d+ (?:passed|failed|error)")
# The judge numbers every value it can cite, which adds about a tenth on top.
SPLIT_ABOVE_BYTES = 430_000
NOT_READ = ("사람_최종_검토.md", "냉방20_결과.md")  # P1's own explanation; opened only after scoring


def rebuild_plans(p1_root, product_html, run_id, design_path, work):
    config, output = work / "rebuild.json", work / "rebuilt.json"
    write(config, dict(p1_src=str(p1_root / "src"), product_html=str(product_html), run_id=run_id,
                       design=str(design_path), output=str(output)))
    keep = {k: v for k, v in os.environ.items()
            if not any(word in k.upper() for word in ("KEY", "TOKEN", "SECRET", "SLACK", "NOTION"))}
    keep.update(PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONDONTWRITEBYTECODE="1")
    subprocess.run([sys.executable, "-m", "eval_harness.p1_plan_rebuild", str(config)],
                   cwd=work, env=keep, check=True, timeout=300, capture_output=True)
    return {item["tc_id"]: item for item in read(output)}


def code_match(saved, rebuilt):
    """IDENTICAL, TC_PART_IDENTICAL (only P1's shared helper differs) or DIFFERENT."""
    if saved == rebuilt:
        return "IDENTICAL"
    if saved.count(TC_PART) == rebuilt.count(TC_PART) == 1:
        if saved.split(TC_PART)[1] == rebuilt.split(TC_PART)[1]:
            return "TC_PART_IDENTICAL"
    return "DIFFERENT"


def restore_layout(source, run, execution, tc_ids):
    """Copy saved files to the paths the Run itself recorded, verified by hash."""
    by_hash = {digest(p): p for p in sorted(source.rglob("*")) if p.is_file() and not p.is_symlink()}
    for path in source.glob("*.json"):
        shutil.copyfile(path, run / path.name)
    absent = []
    for row in execution_rows(execution):
        wanted = dict(row.get("evidence_sha256") or {})
        if row.get("test_file"):
            wanted[row["test_file"]] = row.get("test_sha256")
        for name, expected in wanted.items():
            target = child(run, name)
            # Same TC, same file name, other content: a changed file, not an absent one.
            named = child(source, str(row.get("test_id"))) / Path(name).name
            found = by_hash.get(expected) or (named if named.is_file() and not named.is_symlink() else None)
            if found:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(found, target)
            else:
                absent.append(name)
    for tc_id in tc_ids:
        folder = child(source, tc_id)
        for path in folder.glob("*.json") if folder.is_dir() else ():
            target = run / "agent3_candidates" / tc_id / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    return absent


def without_empty(value):
    """Drop null and empty fields only. Lossless: absent means null or empty here."""
    if isinstance(value, dict):
        return {k: without_empty(v) for k, v in value.items() if v is not None and v != [] and v != {} and v != ""}
    return [without_empty(v) for v in value] if isinstance(value, list) else value


def log_digest(text, sha256):
    """Every recorded fact of a trial log, without pytest's source listing.

    P1 v2 logs of failed trials repeat the test source, so the raw logs of one Run
    exceed the log budget and the failed ones would be the first to be left out.
    """
    observations, records = [], []
    for line in text.splitlines():
        if line.startswith(OBSERVED):
            event = json.loads(line[len(OBSERVED):])
            observations.append(dict(result_id=event["assertion"]["result_id"], actual=event["actual"],
                                     matched=event["matched"]))
        elif RECORD_LINE.match(line):
            records.append(line.strip())
    return dict(sha256=sha256, observations=observations, records=records)


def use_log_digests(packet, run, execution):
    support = packet.sources.get("execution", {}).get("verified_support")
    if not isinstance(support, dict):
        return
    digests = {}
    for row in execution_rows(execution):
        name = row.get("stdout_file")
        path = child(run, name) if name else None
        if path and path.is_file() and digest(path) == row["evidence_sha256"].get(name):
            digests[name] = log_digest(path.read_text(encoding="utf-8"), digest(path))
    support["files"] = {k: v for k, v in support["files"].items() if k not in digests}
    support["omissions"] = [o for o in support["omissions"]
                            if not (isinstance(o, dict) and o.get("file") in digests)]
    support["log_digests"] = digests
    support["log_digest_boundary"] = ("해시가 맞는 전체 로그에서 프로그램이 뽑은 관찰값·준비·복원·결과 줄. "
                                      "pytest가 덧붙인 시험 코드 목록만 뺐음")


def split_a3(packet, tc_ids):
    """Agent 3 works TC by TC, so an oversized packet is split by TC, never cut.

    Each part is judged on the full rubric; the caller keeps the lowest score per
    criterion because one wrong TC is a fault of the whole output.
    """
    if len(encode(packet.model_dump()).encode("utf-8")) <= SPLIT_ABOVE_BYTES or len(tc_ids) < 2:
        return [packet]
    parts, half = [], (len(tc_ids) + 1) // 2
    for group in (tc_ids[:half], tc_ids[half:]):
        part = packet.model_copy(deep=True)
        def mine(name):
            owner = [tc for tc in tc_ids if tc in name.split("/")]
            return not owner or owner[0] in group
        sources = part.sources
        design = sources["context"]["upstream"]["agent2_test_design.json"]
        design["test_cases"] = [case for case in design["test_cases"] if case["tc_id"] in group]
        sources["artifact"] = {k: v for k, v in sources["artifact"].items() if mine(k)}
        trace, support = sources["trace"], sources["execution"]["verified_support"]
        trace["checkpoints_and_attempts"] = {k: v for k, v in trace["checkpoints_and_attempts"].items() if mine(k)}
        support["files"] = {k: v for k, v in support["files"].items() if mine(k)}
        support["log_digests"] = {k: v for k, v in support["log_digests"].items() if mine(k)}
        support["omissions"] = [o for o in support["omissions"] if not isinstance(o, dict) or mine(o.get("file", ""))]
        trace["part"] = dict(tc_ids=group, note="자료가 커서 TC별로 나눈 묶음. 여기 없는 TC는 빠진 것이 아니라 다른 묶음에서 평가함")
        parts.append(JudgePacket.model_validate(part.model_dump()))
    return parts


def grade_observations(run, design, execution, plans, matches):
    """A3-03 on a saved copy: TC -> proven plan -> hash-verified log -> result."""
    rows = {row["test_id"]: row for row in execution.get("candidate_results") or []}
    results, evidence = {}, []
    for case in design["test_cases"]:
        tc_id = case["tc_id"]
        row, log = rows.get(tc_id), None
        if row:
            log = child(run, row["stdout_file"])
        if not row:
            results[tc_id] = judgment("REVIEW", "이 TC를 실행한 기록 없음(자동화 제외 포함); 통과로 보지 않음")
        elif not log.is_file():
            results[tc_id] = judgment("REVIEW", "시험 로그가 공개 사본에 없어 확인 불가")
        elif digest(log) != row["evidence_sha256"].get(row["stdout_file"]):
            results[tc_id] = judgment("REVIEW", "시험 로그가 실행 기록의 해시와 달라 관찰 대조 보류(A4-03에서 불일치로 판정)")
        elif matches.get(tc_id) not in {"IDENTICAL", "TC_PART_IDENTICAL"}:
            results[tc_id] = judgment("REVIEW", "저장된 시험 코드로 실행 계획을 증명하지 못해 확인 불가")
        else:
            results[tc_id] = compare(case, plans[tc_id]["plan"], log.read_text(encoding="utf-8"),
                                     run_id=run.name, outcome=row["source_outcome"])
            evidence.append(dict(file=row["stdout_file"], sha256=row["evidence_sha256"][row["stdout_file"]]))
    verdicts = {r["verdict"] for r in results.values()}
    verdict = "FAIL" if "FAIL" in verdicts else "REVIEW" if "REVIEW" in verdicts or not results else "PASS"
    reasons = dict.fromkeys(r["reason"] for r in results.values() if r["verdict"] == verdict)
    note = "계획은 같은 TC로 다시 만들었고, 그 계획의 시험 코드가 저장된 코드와 같은지 확인함. "
    return judgment(verdict, note + " / ".join(reasons), evidence), results


def load(p1_root, run_folder, srs, product_html, work, *, target_commit, oracle=None, rebuild=rebuild_plans):
    """Return packets, program scores and an honest inventory for one saved Run."""
    source, work = Path(run_folder).resolve(), Path(work).resolve()
    if work.is_relative_to(Path(p1_root).resolve()):
        raise ValueError("Work folder must be outside Project 1")
    before = {p.relative_to(source).as_posix(): digest(p) for p in sorted(source.rglob("*")) if p.is_file()}
    run = work / "p1/runs" / source.name
    run.mkdir(parents=True, exist_ok=False)
    design, execution, request = (read(source / name) for name in (
        "agent2_test_design.json", "validation_execution.json", "request.json"))
    tc_ids = [case["tc_id"] for case in design["test_cases"]]
    absent = restore_layout(source, run, execution, tc_ids)
    shutil.copyfile(srs, run / "srs_snapshot.md")

    plans = rebuild(Path(p1_root).resolve(), Path(product_html).resolve(), source.name,
                    source / "agent2_test_design.json", work)
    rows = {row["test_id"]: row for row in execution.get("candidate_results") or []}
    matches = {}
    for tc_id in tc_ids:
        built = plans.get(tc_id, {})
        saved = child(run, rows[tc_id]["test_file"]) if tc_id in rows else None
        if not saved or not saved.is_file():
            matches[tc_id] = "SAVED_CODE_ABSENT"
        elif "code" not in built:
            matches[tc_id] = "REBUILD_FAILED"
        else:
            matches[tc_id] = code_match(saved.read_bytes().decode("utf-8"), built["code"])
        if matches[tc_id] in {"IDENTICAL", "TC_PART_IDENTICAL"}:
            folder = run / "agent3_candidates" / tc_id
            write(folder / "agent3_automation_plan.json", built["plan"])
            write(folder / "agent3_ui_observation.json", built["observation"])

    checks = local_checks(run, True, True)
    # The copy is only read, so asset protection says nothing about P1's own Run.
    checks = [c for c in checks if c["rule"] != "E04.ASSET_PROTECTION"]
    a303, per_tc = grade_observations(run, design, execution, plans, matches)
    scores = python_scores(run, checks, absent=frozenset(absent), observation_grade=a303)
    oracle = oracle or {"status": "DRAFT", "expectations": []}
    packets = collect_packets(run, work, SimpleNamespace(case_id=request["request_id"]),
                              dict(request=request, oracle=oracle, target_commit=target_commit), checks)
    note = dict(
        kind="PUBLISHED_COPY_OF_SAVED_RUN",
        srs="같은 커밋의 SRS 파일. 실행 당시 SRS라는 저장 해시는 없어 동일성은 미검증",
        plan="계획서는 사본에 없음. 같은 TC로 다시 만들었고 시험 코드 대조로 확인한 것만 포함",
        plan_code_match=dict(Counter(matches.values())),
        absent_evidence=dict(Counter(Path(name).name for name in absent)),
        empty_fields="TC와 계획에서 값이 없는 칸(null·빈 목록)은 줄여 뺐음. 칸이 안 보이면 원본 값이 비어 있다는 뜻",
        boundary="빠진 파일은 P1의 잘못이나 실행 실패의 증거가 아님. 확인할 수 없으면 REVIEW로 판단")
    for packet in packets.values():
        packet.sources["trace"]["saved_copy"] = note
        if packet.agent_id == "A3" and tc_ids and "new_plan" in packet.sources["artifact"]:
            packet.sources["artifact"]["new_plan"] = "ABSENT_FROM_SAVED_COPY"
        use_log_digests(packet, run, execution)
        for part in (packet.sources["artifact"], packet.sources["context"].get("upstream", {})):
            for name, value in part.items():
                if name.endswith(("agent2_test_design.json", "agent3_automation_plan.json")):
                    part[name] = without_empty(value)
    parts = split_a3(packets["A3"], tc_ids) if "A3" in packets else []
    if len(parts) > 1:
        del packets["A3"]
        packets.update({f"A3-{i}": part for i, part in enumerate(parts, 1)})
    after = {p.relative_to(source).as_posix(): digest(p) for p in sorted(source.rglob("*")) if p.is_file()}
    if before != after:
        raise ValueError("Saved Run changed while reading")
    return dict(version=VERSION, run_id=source.name, request=request, design=design, execution=execution,
                run=run, tc_ids=tc_ids, checks=checks, python_evaluation=scores, observations=per_tc,
                plan_match=matches, absent=absent, packets=packets, saved_copy=note,
                not_read=[name for name in NOT_READ if (source / name).exists()], source_files=len(before))
