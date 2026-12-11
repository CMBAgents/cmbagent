"""The steps that check an independent review's findings and the plan's step cap.

The failure this pins: a staged run with the loop engineer, a plan of cap length (8 steps, cap 8) whose last step
writes the Results, and `review_rounds` 2. Both review rounds had findings, so two check steps were inserted after
the last engineer step (STEP 8/9, then STEP 9/10). After the second check the adaptive reviewer asked for a rewrite
of the remaining tail (the Results step), and `merge_plan` counted the two check steps as completed steps of the
plan: 9 completed, cap 8, no slot left, so it kept none of the replanned tail and dropped the Results step. The
engine ended with every executed step fulfilled, no Results report, and `analysis_status.json` left at
"in_progress" by the checkpoint written before the cut; the caller threw the analysis away and planned again.

Pinned here, driving the real graph (`run_step`, `independent_review`, `adaptive_review`, `replan_tail`,
`format_tail`, `merge_plan`) with the sub-graphs, the review call and the models stubbed:
  (1) check steps do not count against the plan's step cap: they are bounded by `review_rounds` (one per round at
      most), and the plan's remaining steps, the Results step among them, run after them;
  (2) the replanner is told the free slots of the plan's own steps;
  (3) a replan that finds no free slot while steps of the plan remain is refused, never a cut of those steps; the
      refusal is recorded;
  (4) the engine's status record is written again after a merge, so it never describes a plan the run no longer
      has;
  (5) a run without the workflow layer is unchanged.

    PYTHONPATH=. python -m pytest tests/test_review_steps_cap.py
"""

import json
import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr_nodes
from cmbagent_lg.deep_research.graph import build_deep_research_graph
from cmbagent_lg.deep_research.schemas import AdaptiveReview
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug.schemas import StepVerdict
from cmbagent_lg.workflow import review

RESULTS = "Write the final Results deliverable with provenance-qualified conclusions"
MAIN_TASK = "Analyse the provided table, compute the summary quantities and write the Results."


@pytest.fixture(autouse=True)
def _local_execution(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def _eng(name):
    return Step(sub_task=name, sub_task_agent="engineer", bullet_points=[f"do {name}"])


def _results_step():
    return Step(sub_task=RESULTS, sub_task_agent="researcher",
                bullet_points=["Write the Results section from the persisted products of the earlier steps."])


def _plan(cap):
    return Plan(sub_tasks=[_eng(f"engineer step {i}") for i in range(1, cap)] + [_results_step()],
                workflow="staged")


class _Engineer:
    """self_debug stand-in: writes the step's script and an output, and is fulfilled."""

    def __init__(self):
        self.ran = []

    def invoke(self, inp, context=None):
        n = inp["step_number"]
        self.ran.append((n, inp["step"].sub_task, getattr(inp["step"], "kind", None)))
        wd = Path(inp["work_dir"])
        (wd / "codebase").mkdir(parents=True, exist_ok=True)
        (wd / "codebase" / f"step_{n}.py").write_text(f"print({n})\n")
        (wd / "data").mkdir(parents=True, exist_ok=True)
        (wd / "data" / f"out_{n}.json").write_text(json.dumps({"step": n}))
        return {"step_number": n, "attempts": 1, "escalated": False, "execution_stdout": f"{n}\n",
                "current_step_verdict": StepVerdict(fulfilled=True, feedback="", unmet_requirements=[])}


class _Researcher:
    """researcher stand-in: writes `reports/step_N.md` and is fulfilled."""

    def __init__(self):
        self.ran = []

    def invoke(self, inp, context=None):
        n = inp["step_number"]
        self.ran.append((n, inp["step"].sub_task))
        wd = Path(inp["work_dir"])
        (wd / "reports").mkdir(parents=True, exist_ok=True)
        path = wd / "reports" / f"step_{n}.md"
        path.write_text("# Results\n\nThe quantities, from the persisted products.\n")
        return {"step_number": n, "attempts": 1, "current_report": path.read_text(), "report_path": str(path),
                "current_step_verdict": StepVerdict(fulfilled=True, feedback="", unmet_requirements=[])}


class _Prose:
    """chat_model stand-in for the adaptive reviewer (critic) and the replanner (generator)."""

    def __init__(self, seen):
        self.seen = seen

    def invoke(self, msgs, config=None):
        self.seen.append({"tag": (config or {}).get("tags", [None])[0], "user": msgs[-1].content})
        return types.SimpleNamespace(text="prose")


class _Formatter:
    """The formatter: the adaptive verdict asks for a rewrite after a check step only (as in the run), and the
    replanned tail is the Results step."""

    def __init__(self, adapt_after):
        self.adapt_after = adapt_after
        self.calls = 0

    def with_structured_output(self, schema):
        fmt = self

        class _S:
            def invoke(self, msgs, config=None):
                if schema is AdaptiveReview:
                    fmt.calls += 1
                    adapt = fmt.adapt_after(fmt.calls)
                    return AdaptiveReview(needs_adaptation=adapt,
                                          recommendations=["state the provenance of each value"] if adapt else [],
                                          reason="r")
                return schema(sub_tasks=[{"sub_task": RESULTS, "sub_task_agent": "researcher",
                                          "bullet_points": ["Qualify each conclusion by the product it rests on."]}])
        return _S()


def _drive(tmp_path, monkeypatch, cap=8, rounds=2, adapt_after=None, **ctx_kw):
    """Run the compiled deep_research graph on a plan of `cap` steps (the last writes the Results), with
    `rounds` review rounds that each have findings."""
    eng, res, seen = _Engineer(), _Researcher(), []
    monkeypatch.setattr(dr_nodes, "self_debug_graph", eng)
    monkeypatch.setattr(dr_nodes, "researcher_graph", res)
    monkeypatch.setattr(dr_nodes, "chat_model", lambda *a, **k: _Prose(seen))
    fmt = _Formatter(adapt_after or (lambda k: False))
    monkeypatch.setattr(dr_nodes, "_formatter", lambda ctx: fmt)
    reviews = []

    def review_once(work_dir, c, model_name=None, previous=None):
        reviews.append(previous)
        return {"verdict": "findings", "findings": [
            {"title": f"finding {len(reviews)}", "evidence": "codebase/step_1.py:1", "action": "check it"}]}
    monkeypatch.setattr(review, "review_once", review_once)
    base = dict(main_task=MAIN_TASK, maximum_number_of_steps_in_plan=cap, review_rounds=rounds,
                workflow="staged", engineer_mode="one_shot")
    base.update(ctx_kw)
    ctx = PlanContext(**base)
    wd = tmp_path / "run"
    wd.mkdir(parents=True)
    final = build_deep_research_graph().invoke({"plan": _plan(cap), "work_dir": str(wd)}, context=ctx)
    return types.SimpleNamespace(final=final, eng=eng, res=res, seen=seen, reviews=reviews, wd=wd, fmt=fmt)


def _status(wd):
    return json.loads((wd / "logs" / "analysis_status.json").read_text())


# ── (1) the run of the report: two review rounds with findings, then a rewrite of the Results tail ─────────────


def test_the_results_step_runs_after_two_review_checks_and_a_replan_at_the_cap(tmp_path, monkeypatch):
    # The adaptive reviewer is called after steps 1..6, skipped after the two insertions, and called after the
    # second check step (its 7th call): that is the call that asks for a rewrite, as in the run.
    r = _drive(tmp_path, monkeypatch, cap=8, adapt_after=lambda k: k == 7)
    plan = r.final["plan"]
    kinds = [s.kind for s in plan.sub_tasks]
    assert kinds.count("review") == 2                                   # one check step per round, no more
    assert len(plan.sub_tasks) == 10 and plan.sub_tasks[-1].sub_task == RESULTS
    assert [k for k in kinds[:7]] == [None] * 7 and kinds[7:9] == ["review", "review"]
    # The Results step ran last, as step 10, and wrote its report.
    assert r.res.ran == [(10, RESULTS)]
    assert (r.wd / "reports" / "step_10.md").is_file()
    outcomes = r.final["step_outcomes"]
    assert len(outcomes) == 10 and all(o["fulfilled"] for o in outcomes)
    st = _status(r.wd)
    assert st["status"] == "complete" and st["n_steps"] == 10 and st["final_step_agent"] == "researcher"
    # The replan was merged without a cut: the two check steps took none of the plan's slots.
    hist = r.final["adaptive_history"]
    assert len(hist) == 1 and hist[0]["after_step"] == 9 and "truncation" not in hist[0]
    assert hist[0]["new_tail"] == [RESULTS]
    # The replanner was told the slot the plan's own steps leave, not "no step can be added".
    replan_prompt = next(s["user"] for s in r.seen if s["tag"] == "replan_tail")
    assert "AT MOST 1 step." in replan_prompt and "EMPTY tail" not in replan_prompt


def test_check_steps_are_bounded_by_review_rounds_not_by_the_cap(tmp_path, monkeypatch):
    for rounds in (1, 2, 3):
        r = _drive(tmp_path / str(rounds), monkeypatch, cap=4, rounds=rounds)
        plan = r.final["plan"]
        assert [s.kind for s in plan.sub_tasks].count("review") == rounds == len(r.reviews)
        assert plan.sub_tasks[-1].sub_task == RESULTS and len(plan.sub_tasks) == 4 + rounds
        assert r.res.ran == [(4 + rounds, RESULTS)]
        assert _status(r.wd)["status"] == "complete"


# ── (2)/(3) merge_plan and the replanner's budget ──────────────────────────────────────────────────────────────


def _review_step(i):
    return Step(sub_task=f"check {i}", sub_task_agent="engineer", bullet_points=["b"], kind="review")


def _merge(prefix, existing_tail, new_tail, cap):
    ctx = PlanContext(main_task=MAIN_TASK, maximum_number_of_steps_in_plan=cap)
    state = {"plan": Plan(sub_tasks=list(prefix) + list(existing_tail)), "step_index": len(prefix) + 1,
             "new_tail": Plan(sub_tasks=list(new_tail)),
             "adaptive_review": AdaptiveReview(needs_adaptation=True, recommendations=["rewrite"]),
             "adaptive_history": []}
    return dr_nodes.merge_plan(state, types.SimpleNamespace(context=ctx))


def test_merge_does_not_count_check_steps_against_the_cap():
    prefix = [_eng(f"e{i}") for i in range(1, 8)] + [_review_step(1), _review_step(2)]
    out = _merge(prefix, [_results_step()], [_eng("extra"), _results_step()], cap=8)
    tasks = out["plan"].sub_tasks
    # One own slot is left (7 own steps done, cap 8): the tail of two is cut to its Results step (the last step
    # stands for the deliverable when the task names no file), and the cut is recorded.
    assert [s.sub_task for s in tasks] == [s.sub_task for s in prefix] + [RESULTS]
    trunc = out["adaptive_history"][-1]["truncation"]
    assert trunc["completed"] == 7 and trunc["slots"] == 1 and trunc["review_steps_done"] == 2


def test_a_replan_with_no_free_slot_is_refused_while_plan_steps_remain(capsys):
    # A plan already at its cap in own steps (a planner that wrote more steps than the cap allows): a replan
    # after the cap was reached used to keep none of the new tail and drop the remaining steps, the Results step
    # among them. It is refused: the remaining steps stay, and the refusal is recorded.
    prefix = [_eng(f"e{i}") for i in range(1, 5)]
    out = _merge(prefix, [_results_step()], [_eng("something else")], cap=4)
    assert [s.sub_task for s in out["plan"].sub_tasks] == [f"e{i}" for i in range(1, 5)] + [RESULTS]
    entry = out["adaptive_history"][-1]
    assert entry["new_tail"] == [RESULTS] and entry["refused"]["reason"].startswith("no free slot")
    assert "refused" in capsys.readouterr().err


def test_the_replanner_budget_counts_the_plans_own_steps():
    ctx = PlanContext(main_task="t", maximum_number_of_steps_in_plan=8)
    plan = Plan(sub_tasks=[_eng(f"e{i}") for i in range(1, 8)] + [_review_step(1), _review_step(2), _results_step()])
    assert dr_nodes._free_slots(ctx, 9, plan) == (8, 1)
    assert dr_nodes._free_slots(PlanContext(main_task="t", maximum_number_of_steps_in_plan=None), 9, plan) is None


# ── (4) the status record follows the merged plan ─────────────────────────────────────────────────────────────


def test_the_status_record_is_written_again_after_a_merge(tmp_path):
    ctx = PlanContext(main_task=MAIN_TASK, maximum_number_of_steps_in_plan=4)
    steps = [_eng("e1"), _eng("e2"), _eng("e3"), _results_step()]
    outcomes = [{"step_number": i, "fulfilled": True} for i in (1, 2)]
    dr_nodes._checkpoint(str(tmp_path), Plan(sub_tasks=steps), outcomes, ["s1", "s2"])
    assert _status(tmp_path)["n_steps"] == 4
    state = {"plan": Plan(sub_tasks=steps), "step_index": 3, "work_dir": str(tmp_path),
             "step_outcomes": outcomes, "step_summaries": ["s1", "s2"],
             "new_tail": Plan(sub_tasks=[_results_step()]),
             "adaptive_review": AdaptiveReview(needs_adaptation=True, recommendations=["merge"]),
             "adaptive_history": []}
    out = dr_nodes.merge_plan(state, types.SimpleNamespace(context=ctx))
    assert len(out["plan"].sub_tasks) == 3
    st = _status(tmp_path)
    assert st["n_steps"] == 3 and st["status"] == "in_progress"
    run = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())
    assert len(run["plan"]["sub_tasks"]) == 3 and run["step_summaries"] == ["s1", "s2"]


# ── (5) without the workflow layer ─────────────────────────────────────────────────────────────────────────────


def test_without_the_workflow_layer_the_run_is_unchanged(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no review on the default path")
    monkeypatch.setattr(review, "review_once", boom)
    eng, res = _Engineer(), _Researcher()
    monkeypatch.setattr(dr_nodes, "self_debug_graph", eng)
    monkeypatch.setattr(dr_nodes, "researcher_graph", res)
    ctx = PlanContext(main_task=MAIN_TASK, maximum_number_of_steps_in_plan=4, adaptive_planning=False)
    final = build_deep_research_graph().invoke({"plan": _plan(4), "work_dir": str(tmp_path)}, context=ctx)
    assert [s.kind for s in final["plan"].sub_tasks] == [None] * 4
    assert [n for n, *_ in eng.ran] == [1, 2, 3] and res.ran == [(4, RESULTS)]
    assert _status(tmp_path)["status"] == "complete"
    assert not list((tmp_path / "logs").glob("review_round_*.json"))
