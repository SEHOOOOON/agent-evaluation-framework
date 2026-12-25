"""Rebuild P1 Agent 3 plans that a published Run copy left out. No model call.

P1 Agent 3 connects a TC to the screen with fixed rules, so the same TC gives the
same plan. This runs in its own process because it imports P1's modules. The caller
trusts a plan only after comparing the regenerated test code with the saved one.

usage: python -m eval_harness.p1_plan_rebuild <config.json>
config: {p1_src, product_html, run_id, design, output}
"""
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
import sys

_STATE = {}


def _start(p1_src, html, run_id):
    sys.path.insert(0, p1_src)
    import qa_pipeline_agent3
    import qa_pipeline_feature_map
    _STATE.update(a3=qa_pipeline_agent3, fm=qa_pipeline_feature_map, html=Path(html), run_id=run_id)


def _build(raw):
    a3, fm, html = _STATE["a3"], _STATE["fm"], _STATE["html"]
    try:
        tc = a3.ProductTestCaseCandidate.model_validate(raw)
        eligibility = a3.evaluate_agent3_eligibility(tc)
        observation = fm.inspect_product_ui(html, tc) if fm.uses_product_map(tc) else a3.inspect_target_ui(
            html, required_selectors=set(eligibility.required_selectors),
            required_harness_keys=set(eligibility.required_harness_keys),
            discover_generic=eligibility.generic_discovery_required)
        plan = a3.assemble_tc_bindings(tc, a3.resolve_tc_bindings(tc, observation))
        plan, _ = a3._normalize_agent3_plan_values(plan, observation)
        return dict(tc_id=raw["tc_id"], plan=plan.model_dump(mode="json"),
                    observation=observation.model_dump(mode="json"),
                    code=a3.compile_automation_candidate(_STATE["run_id"], tc, plan))
    except Exception as exc:  # reported per TC; one unsupported TC must not hide the others
        return dict(tc_id=raw.get("tc_id"), error=type(exc).__name__)


def retry_failed(built, cases, build=_build):
    """Four browsers at once can make one fail on a busy PC. Try those once more, alone."""
    return [build(case) if "error" in item else item for item, case in zip(built, cases)]


def main():
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    cases = json.loads(Path(config["design"]).read_text(encoding="utf-8"))["test_cases"]
    with ProcessPoolExecutor(4, initializer=_start,
                             initargs=(config["p1_src"], config["product_html"], config["run_id"])) as pool:
        built = list(pool.map(_build, cases))
    if any("error" in item for item in built):
        _start(config["p1_src"], config["product_html"], config["run_id"])
        built = retry_failed(built, cases)
    Path(config["output"]).write_text(json.dumps(built, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
