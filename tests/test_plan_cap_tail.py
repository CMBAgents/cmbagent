"""The plan cap and the replanned tail (`merge_plan`, `replan_tail`, `deep_research/deliverables.py`).

The measured failure: `merge_plan` kept the first `cap − completed` steps of a replanned tail and
dropped the rest with no record, and the replanner was never told how many steps remained. The
replanner puts the step that assembles and writes the run's final output last, so the cut removed
exactly that step: in one benchmark series 24 of 47 replanned tails were longer than the free
slots, 12 cuts dropped the step writing the answer file, and 8 runs ended with no answer. One
replan, after step 3 of a 4-step cap, wrote the tail (compute the weighted index; its derivative
per group; "Read the persisted artifacts from disk and assemble the final `answer.json`"); only the
first was kept, and its last bullet read "Do not touch `answer.json` here."

Pinned here, with the tails' shapes and neutral names:
  (1) the replanner is told the step budget (cap, completed, free slots);
  (2) a cut keeps the step(s) that write the task's deliverable, else the tail's last step, and
      drops from the middle;
  (3) every cut is recorded in `adaptive_history` and logged, with the dropped steps.

    PYTHONPATH=. python -m pytest tests/test_plan_cap_tail.py
"""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr_nodes
from cmbagent_lg.deep_research.deliverables import (
    fit_tail,
    produces_deliverable,
    task_deliverables,
)
from cmbagent_lg.deep_research.prompts import adaptive_replanner_user, step_budget_block
from cmbagent_lg.deep_research.schemas import AdaptiveReview
from cmbagent_lg.planning.schemas import Plan, Step

# The task text as the runner gives it: the delivery instruction names the absolute path.
MAIN_TASK = (
    "Compute the weighted index for every group.\n\n"
    "## Data\n\nThe inputs are described in `DATA.md`; read `tables/groups.csv` only.\n\n"
    "## Deliverable\n\n`answer.json`, valid against `answer.schema.json`: the values above for "
    "every group. Keep your code and a short report next to it.\n\n"
    "# How to deliver the answer\n\n"
    "Write the answer as JSON to the absolute path `/work/run_7/answer.json`. It must be valid "
    "against this JSON schema:\n\n```json\n{}\n```\n\n"
    "Before writing the file, print the values and check them."
)


def _step(sub_task, *bullets, agent="engineer"):
    return Step(sub_task=sub_task, sub_task_agent=agent, bullet_points=list(bullets) or [f"do {sub_task}"])


def _done(n):
    return [_step(f"completed step {i}") for i in range(1, n + 1)]


INDEX = _step(
    "From the rescaled table already saved in `data/base_table.npz`, compute the weighted index at "
    "the 14 required points; persist it to disk.",
    "Persist the index to `data/weighted_index.npz` plus a sidecar `data/weighted_index.json`.",
    "Print the index at four points and confirm they are finite. Do not touch `answer.json` here.")
DERIVATIVE = _step("Compute the derivative of the index per group and save it to `data/derivative.npz`.")
ASSEMBLE = _step(
    "Read the persisted artifacts from disk and assemble the final `answer.json`, validate it "
    "against the schema and print every value.",
    "Load `data/weighted_index.npz` and `data/derivative.npz`.")
REPORT = _step("Write the report from `answer.json` and the saved artifacts.",
               "Read `answer.json` and write `report.md`.", agent="researcher")


def _merge(prefix, tail, cap=4, main_task=MAIN_TASK, history=None):
    ctx = PlanContext(main_task=main_task, maximum_number_of_steps_in_plan=cap)
    state = {
        "plan": Plan(sub_tasks=list(prefix) + [_step("old tail step")]),
        "step_index": len(prefix) + 1,
        "new_tail": Plan(sub_tasks=list(tail)),
        "adaptive_review": AdaptiveReview(needs_adaptation=True, recommendations=["rewrite"]),
        "adaptive_history": list(history or []),
    }
    return dr_nodes.merge_plan(state, types.SimpleNamespace(context=ctx))


# ── (1) the replanner is told the budget ────────────────────────────────────────

def test_the_replanner_prompt_states_the_free_slots():
    text = adaptive_replanner_user("c", "r", ["x"], step_budget=(4, 2))
    assert "STEP BUDGET" in text and "capped at 4 steps" in text and "AT MOST 2 steps" in text
    assert "use 2 of them" in text and "LAST step of the tail must produce" in text
    assert "AT MOST 1 step." in step_budget_block(4, 1)
    assert "EMPTY tail" in step_budget_block(4, 0)
    # Without a budget the prompt is exactly as before.
    assert adaptive_replanner_user("c", "r", ["x"]) == adaptive_replanner_user("c", "r", ["x"], step_budget=None)
    assert "STEP BUDGET" not in adaptive_replanner_user("c", "r", ["x"])


def test_replan_tail_sends_the_budget(monkeypatch):
    seen = []

    class _M:
        def invoke(self, msgs, config=None):
            seen.append(msgs[-1].content)
            return types.SimpleNamespace(text="tail")
    monkeypatch.setattr(dr_nodes, "chat_model", lambda *a, **k: _M())
    ctx = PlanContext(main_task="t", maximum_number_of_steps_in_plan=4)
    state = {"plan": Plan(sub_tasks=_done(3) + [_step("s4")]), "step_index": 4,
             "adaptive_review": AdaptiveReview(needs_adaptation=True, recommendations=["r"]),
             "step_summaries": ["a", "b", "c"], "step_outcomes": [{"fulfilled": True}] * 3}
    assert dr_nodes.replan_tail(state, types.SimpleNamespace(context=ctx))["raw_tail"] == "tail"
    assert "AT MOST 1 step." in seen[0] and "use 3 of them" in seen[0]


# ── (2) which steps write the deliverable ───────────────────────────────────────

def test_the_deliverable_is_the_file_the_task_asks_to_be_written():
    assert task_deliverables(MAIN_TASK) == ["answer.json"]
    assert task_deliverables("Fit the model and save the final table to results.csv and the "
                             "figure to `plots/fit.png`. Load the inputs from `raw.csv`.") == \
        ["results.csv", "fit.png"]
    assert task_deliverables("Do not overwrite `inputs.csv`; print the mean.") == []
    assert task_deliverables(None) == []


@pytest.mark.parametrize("step,writes", [
    (ASSEMBLE, True),
    (INDEX, False),        # names it only under "Do not touch"
    (REPORT, False),       # reads it
    (DERIVATIVE, False),
    (_step("Compute, persist them, then assemble the full `answer.json` from the persisted "
           "intermediates, validate against the schema, and print all values."), True),
    (_step("Finalize", "Write `answer.json` with every value."), True),
    (_step("Check", "Validate `answer.json` against the schema; do not write it."), False),
])
def test_a_step_writes_the_deliverable_only_when_a_write_verb_governs_it(step, writes):
    assert produces_deliverable(step, ["answer.json"]) is writes


# ── (3) the cut ─────────────────────────────────────────────────────────────────

def test_the_measured_cut_keeps_the_assembly_step(capsys):
    """After step 3 of a 4-step cap: tail of 3, 1 slot. The old cut kept the index step."""
    out = _merge(_done(3), [INDEX, DERIVATIVE, ASSEMBLE])
    plan = [s.sub_task for s in out["plan"].sub_tasks]
    assert plan[:3] == ["completed step 1", "completed step 2", "completed step 3"]
    assert plan[3] == ASSEMBLE.sub_task and len(plan) == 4
    t = out["adaptive_history"][-1]["truncation"]
    assert (t["cap"], t["completed"], t["slots"], t["proposed"]) == (4, 3, 1, 3)
    assert t["deliverables"] == ["answer.json"]
    assert [d["tail_index"] for d in t["dropped"]] == [1, 2]
    assert t["dropped"][0]["sub_task"] == INDEX.sub_task
    assert t["kept_as_final"] == [3] and t["final_reason"] == "names a deliverable of the task"
    assert out["adaptive_history"][-1]["new_tail"] == [ASSEMBLE.sub_task]
    err = capsys.readouterr().err
    assert "[merge_plan] the replanned tail has 3 step(s) and 1 slot(s) remain (cap 4, 3 completed)" in err
    assert "dropped #1 From the rescaled table" in err and "#2 Compute the derivative" in err


def test_the_cut_drops_from_the_middle():
    """After step 2: tail of 4, 2 slots. The first step and the assembly step are kept; the
    report after it and the step between are dropped."""
    out = _merge(_done(2), [INDEX, DERIVATIVE, ASSEMBLE, REPORT])
    assert [s.sub_task for s in out["plan"].sub_tasks[2:]] == [INDEX.sub_task, ASSEMBLE.sub_task]
    t = out["adaptive_history"][-1]["truncation"]
    assert [d["tail_index"] for d in t["dropped"]] == [2, 4]
    assert [k["tail_index"] for k in t["kept"]] == [1, 3]


def test_with_no_step_naming_the_deliverable_the_last_step_is_kept():
    """A replanned final step that says "write final deliverable" without naming the file."""
    final = _step("Compute the ratios and summary statistics from the converged arrays, validate "
                  "the schema, and write the final deliverable.")
    out = _merge(_done(3), [_step("Re-evaluate the converged arrays"), final])
    assert [s.sub_task for s in out["plan"].sub_tasks[3:]] == [final.sub_task]
    t = out["adaptive_history"][-1]["truncation"]
    assert t["final_reason"] == "last step of the proposed tail" and t["kept_as_final"] == [2]
    # A task that names no deliverable: the same.
    out = _merge(_done(3), [INDEX, DERIVATIVE, ASSEMBLE], main_task="analyse the groups")
    assert out["plan"].sub_tasks[3].sub_task == ASSEMBLE.sub_task


def test_one_slot_and_a_tail_of_four():
    """A tail of 4 steps met 1 slot: the per-group steps and the completion were dropped and the
    one kept was the first per-group step; now the assembly step is kept."""
    tail = [_step("Compute the values for group A only"), _step("Compute the values for group B"),
            _step("Complete the remaining groups"), ASSEMBLE]
    out = _merge(_done(3), tail)
    assert [s.sub_task for s in out["plan"].sub_tasks[3:]] == [ASSEMBLE.sub_task]


def test_more_deliverable_steps_than_slots_keeps_the_earliest():
    """A later step that names the file may only place its own output next to it; the earliest
    step that writes the deliverable is the one kept."""
    report = _step("Write the report.", "Write `answer.json` notes into the report as well.",
                   agent="researcher")
    out = _merge(_done(3), [INDEX, ASSEMBLE, report])
    assert [s.sub_task for s in out["plan"].sub_tasks[3:]] == [ASSEMBLE.sub_task]
    out = _merge(_done(2), [INDEX, ASSEMBLE, report])
    assert [s.sub_task for s in out["plan"].sub_tasks[2:]] == [ASSEMBLE.sub_task, report.sub_task]


@pytest.mark.parametrize("sentence", [
    "Write the short report next to `answer.json`.",
    "Write a short `report.md` in the same working directory as `answer.json`.",
    "Read the saved code, the logs, saved result summaries and the final `answer.json`.",
    "Compare against the values stored in `answer.json`.",
    "Use the persisted results store and `answer.json` to write the report.",
])
def test_a_step_that_only_places_or_reads_beside_the_deliverable_does_not_write_it(sentence):
    assert not produces_deliverable(_step("Report", sentence, agent="researcher"), ["answer.json"])


def test_no_slot_left_refuses_the_replan_while_steps_of_the_plan_remain():
    # The plan already fills its cap and one of its steps remains: a cut to zero slots dropped that step with the
    # whole new tail, and the step that writes the deliverable with it. The replan is refused and recorded.
    out = _merge(_done(4), [INDEX, ASSEMBLE])
    assert [s.sub_task for s in out["plan"].sub_tasks[4:]] == ["old tail step"]
    entry = out["adaptive_history"][-1]
    assert "truncation" not in entry and entry["refused"]["proposed"] == [INDEX.sub_task, ASSEMBLE.sub_task]
    assert entry["new_tail"] == ["old tail step"]


def test_no_slot_left_and_no_step_left_drops_the_whole_tail_and_says_so():
    # Nothing of the plan remains (the replan after its last step ran out of attempts): the cut stands, recorded.
    ctx = PlanContext(main_task=MAIN_TASK, maximum_number_of_steps_in_plan=4)
    state = {"plan": Plan(sub_tasks=_done(4)), "step_index": 5, "new_tail": Plan(sub_tasks=[INDEX, ASSEMBLE]),
             "adaptive_review": AdaptiveReview(needs_adaptation=True, recommendations=["rewrite"]),
             "adaptive_history": []}
    out = dr_nodes.merge_plan(state, types.SimpleNamespace(context=ctx))
    assert len(out["plan"].sub_tasks) == 4
    t = out["adaptive_history"][-1]["truncation"]
    assert t["slots"] == 0 and len(t["dropped"]) == 2 and t["kept"] == [] and t["final_reason"] is None


def test_a_tail_that_fits_is_not_cut_and_records_no_truncation():
    out = _merge(_done(2), [INDEX, ASSEMBLE])
    assert [s.sub_task for s in out["plan"].sub_tasks[2:]] == [INDEX.sub_task, ASSEMBLE.sub_task]
    assert "truncation" not in out["adaptive_history"][-1]


def test_fit_tail_keeps_the_order():
    tail = list("abcdef")
    fit = fit_tail(tail, 3, [])
    assert [s for _, s in fit.kept] == ["a", "b", "f"]
    assert [s for _, s in fit.dropped] == ["c", "d", "e"]
    assert fit_tail(tail, 6, []).dropped == [] and fit_tail(tail, 0, []).kept == []
