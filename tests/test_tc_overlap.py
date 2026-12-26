from copy import deepcopy

import pytest

from eval_harness.tc_overlap import tc_overlap


def tc(tc_id, target="local.temperature.increase", checks=("panel.setTemp", "card.setTemp:1"), first=1):
    return {"tc_id": tc_id, "title": tc_id, "execution_spec": {
        "operations": [
            {"action_id": "ACT-001", "phase": "PRECONDITION", "action_type": "CLICK", "target": "locked.on", "source_text": tc_id},
            {"action_id": "ACT-002", "phase": "TEST", "action_type": "CLICK", "target": target, "source_text": tc_id},
            {"action_id": "ACT-003", "phase": "RESTORE", "action_type": "RESTORE_SAVED_STATE", "target": tc_id}],
        "verifications": [{"result_id": f"ER-{first + i:03}", "after_action_id": "ACT-002", "target": c, "expected_value": 24}
                          for i, c in enumerate(checks)]}}


@pytest.mark.parametrize("other,kind", [
    (tc("B", first=6), "SAME"),  # only the wording and the numbers differ
    (tc("B", checks=("panel.setTemp",)), "CONTAINED"),
    (tc("B", checks=("history.list.text",)), "SAME_STEPS"),
])
def test_tcs_with_the_same_steps_are_pointed_out(other, kind):
    result = tc_overlap({"test_cases": [tc("A"), other]})
    assert result["pairs"] == [{"tc_ids": ["A", "B"], "kind": kind}] and result["scored"] is False


def test_another_action_start_state_or_timing_is_not_an_overlap():
    start = tc("C")
    start["execution_spec"]["operations"][0]["target"] = "fault.ch05"
    assert tc_overlap({"test_cases": [tc("A"), tc("B", target="local.power.off"), start]})["pairs"] == []
    late = deepcopy(tc("B"))
    for check in late["execution_spec"]["verifications"]:
        check["after_action_id"] = "ACT-001"
    assert tc_overlap({"test_cases": [tc("A"), late]})["pairs"][0]["kind"] == "SAME_STEPS"


def test_a_tc_without_steps_is_reported_as_not_compared():
    assert tc_overlap({"test_cases": [{"tc_id": "A"}]})["not_compared"] == ["A"]
    assert tc_overlap({})["pairs"] == []
