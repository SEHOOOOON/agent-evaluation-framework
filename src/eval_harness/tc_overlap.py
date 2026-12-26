"""Point out new TCs that do the same thing. Recorded for people, never scored."""
from itertools import combinations

VERSION = "tc-overlap-1.0"


def _shape(tc):
    """(what the TC does before restoring, what it checks and when); wording and IDs are left out."""
    spec = tc.get("execution_spec") or {}
    operations = [op for op in spec.get("operations") or [] if op.get("phase") != "RESTORE"]
    if not operations:
        return None
    position = {op.get("action_id"): index for index, op in enumerate(operations)}

    def bare(item, *names):
        return repr(sorted((k, repr(v)) for k, v in item.items() if k not in names))

    steps = tuple(bare(op, "action_id", "source_text") for op in operations)
    checks = {(position.get(v.get("after_action_id")), bare(v, "result_id", "after_action_id"))
              for v in spec.get("verifications") or []}
    return steps, checks


def tc_overlap(design):
    """SAME: same steps and checks. CONTAINED: one TC's checks are all in the other.
    SAME_STEPS: only the checks differ, which can be a deliberate split by rule."""
    shapes, unread = {}, []
    for tc in design.get("test_cases") or []:
        shape = _shape(tc)
        if shape is None:
            unread.append(tc.get("tc_id"))
        else:
            shapes[tc.get("tc_id")] = shape
    pairs = []
    for (a, (steps_a, checks_a)), (b, (steps_b, checks_b)) in combinations(shapes.items(), 2):
        if steps_a != steps_b:
            continue
        kind = "SAME" if checks_a == checks_b else "CONTAINED" if checks_a <= checks_b or checks_b <= checks_a else "SAME_STEPS"
        pairs.append({"tc_ids": [a, b], "kind": kind})
    return {"version": VERSION, "scored": False, "compared": len(shapes), "not_compared": unread, "pairs": pairs}
