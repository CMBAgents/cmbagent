"""The workflow deadline (`PlanContext.workflow_deadline`, `workflow/deadline.py`).

In a benchmark round all four runs of one long case were killed by the runner's 8 h cap and scored 0, one of them
holding a solved answer: step budgets bound one step, but redos, replans, review fix steps and executor reruns each
got fresh budgets. With a deadline one clock decides: an attempt, redo, replan or step starts only when the time left
covers a useful attempt and its final run; a loop attempt's wall budget and an executor run's timeout are clipped to
it; a review round starts only when it fits; steps share the time; at the deadline the run stops cleanly with a stop
for resources (limit "workflow_deadline") and an estimate of the time it would have needed. Without a deadline nothing
changes. Every rule is tested with a fake clock; no model is called and no network is used.

    PYTHONPATH=. python -m pytest tests/test_workflow_deadline.py
"""

import json
from pathlib import Path
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg import persistence
from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr
from cmbagent_lg.deep_research.graph import build_deep_research_graph
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug import nodes as sd
from cmbagent_lg.self_debug.schemas import EngineerResponse, StepVerdict
from cmbagent_lg.workflow import deadline as D
from cmbagent_lg.workflow import review

T0 = 1_000_000.0


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(D, "now", c)
    return c


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def ctx(left=None, **kw):
    """A loop-engineer context whose deadline leaves `left` seconds of work (closing reserve excluded)."""
    base = dict(main_task="t", engineer_mode="loop", workflow="staged", engineer_loop_max_wall_s=2700.0,
                code_execution_timeout=1800, final_review=False)
    if left is not None:
        base["workflow_deadline"] = T0 + 120.0 + left
    base.update(kw)
    return PlanContext(**base)


def _step(name="s", agent="engineer"):
    return Step(sub_task=name, sub_task_agent=agent, bullet_points=[f"do {name}"])


# ── the clock and its rules ──────────────────────────────────────────────


def test_settings_are_validated():
    for bad in (float("inf"), -1, "soon", True):
        with pytest.raises(ValueError):
            PlanContext(main_task="t", workflow_deadline=bad)
    with pytest.raises(ValueError):
        PlanContext(main_task="t", deadline_min_attempt_s=-5)
    c = PlanContext(main_task="t")
    assert c.workflow_deadline is None and c.deadline_closing_reserve_s == 120.0
    assert c.deadline_min_attempt_s == 900.0 and c.deadline_min_step_reserve_s == 600.0


def test_remaining_leaves_the_closing_reserve(clock):
    c = ctx(left=5000)
    assert D.remaining(c) == 5000
    clock.t += 1000
    assert D.remaining(c) == 4000
    assert D.remaining(PlanContext(main_task="t")) == float("inf")


def test_an_attempt_starts_only_when_it_fits_with_its_final_run(clock):
    # Final-run reserve with no run yet: a tenth of the 2700 s wall budget plus a minute = 330 s; need 900 + 330.
    assert D.can_start(ctx(left=1230))[0] is True
    ok, why = D.can_start(ctx(left=1229))
    assert ok is False and "workflow deadline" in why and "1230 s" in why


def test_the_final_run_reserve_follows_the_steps_last_run(clock, tmp_path):
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_2.log").write_text("# returncode=0 timed_out=False elapsed=1000.0s\n")
    assert D.final_run_reserve(ctx(left=10), None, tmp_path, 2) == 1.25 * 1000 + 60
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "step_2_final_run.json").write_text(json.dumps({"wall_s": 2000.0}))
    assert D.final_run_reserve(ctx(left=10), None, tmp_path, 2) == 1800 + 60      # capped at the timeout + 60


def test_a_loop_attempts_wall_budget_is_clipped(clock):
    assert D.attempt_wall(ctx(left=2000), 2700.0) == 2000 - 330
    assert D.attempt_wall(ctx(left=99999), 2700.0) == 2700.0
    assert D.attempt_wall(PlanContext(main_task="t"), 2700.0) == 2700.0


def test_an_executor_runs_timeout_is_clipped(clock):
    assert D.run_timeout(ctx(left=500), 1800) == 500
    assert D.run_timeout(ctx(left=99999), 1800) == 1800
    assert D.run_timeout(ctx(left=-50), 1800) == 1
    assert D.run_timeout(PlanContext(main_task="t"), 1800) == 1800


def test_steps_share_the_time(clock):
    c = ctx(left=10000)
    # Two steps after this one keep 600 s each.
    d = D.step_deadline(c, 2)
    assert d - T0 - 120 == 10000 - 2 * 600
    # Unused time carries over: the next step reads the time left again.
    clock.t += 3000
    assert D.step_deadline(c, 1) - clock.t - 120 == 7000 - 600
    # Never below a useful attempt and its final run when the time left allows them.
    clock.t = T0 + 8500
    assert D.remaining(c) == 1500
    assert D.step_deadline(c, 5) - clock.t - 120 == 900 + 330
    tight = D.step_context(c, 2)
    assert tight.workflow_deadline <= c.workflow_deadline and D.remaining(tight) == 1230


def test_a_review_round_starts_only_when_it_fits(clock):
    # The review call 600 s + a minimal fix step 900 s + a run of the script 330 s.
    assert D.review_fits(ctx(left=1830))[0] is True
    ok, why = D.review_fits(ctx(left=1829))
    assert not ok and "review round" in why


# ── the self_debug graph ─────────────────────────────────────────────────


def test_the_engineer_does_not_start_an_attempt_the_deadline_cannot_hold(clock, tmp_path):
    st = {"step": _step(), "step_number": 1, "work_dir": str(tmp_path), "attempts": 1,
          "current_step_verdict": StepVerdict(fulfilled=False, unmet_requirements=["x"], feedback="fix x")}
    out = sd.engineer(st, types.SimpleNamespace(context=ctx(left=600)))
    assert "workflow deadline" in out["deadline_reached"] and "attempts" not in out
    assert out["deadline_skipped"][0] == {"what": "attempt", "step": 1, "attempt": 2, "why": out["deadline_reached"]}
    assert "current_step_verdict" not in out                       # the last judged verdict stays
    assert sd.route_after_engineer({**st, **out}, None) == "__end__"


def test_the_loop_attempt_gets_the_clipped_wall_budget(clock, tmp_path, monkeypatch):
    from cmbagent_lg.self_debug import loop_engineer as L

    seen = {}

    def run_loop(loop_ctx, system, *a, **k):
        seen["wall"], seen["system"] = loop_ctx.engineer_loop_max_wall_s, system
        return {"final_text": "", "stop": "done", "tokens": 0, "wall_s": 1.0, "final_run_ok": False}

    monkeypatch.setattr(L, "run_loop", run_loop)
    st = {"step": _step(), "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}
    sd._loop_engineer_attempt(st, types.SimpleNamespace(context=ctx(left=2000)), "", 1, None, [])
    assert seen["wall"] == 2000 - 330 and "28 minutes" in seen["system"]
    out = sd._loop_engineer_attempt(st, types.SimpleNamespace(context=ctx(left=2000)), "", 1, None, [])
    assert out["deadline_clipped"] == [{"step": 1, "attempt": 1, "what": "loop wall budget",
                                        "clipped_budget_s": 1670, "own_budget_s": 2700}]
    out = sd._loop_engineer_attempt(st, types.SimpleNamespace(context=ctx()), "", 1, None, [])
    assert seen["wall"] == 2700.0 and "45 minutes" in seen["system"] and "deadline_clipped" not in out
    out = sd._loop_engineer_attempt(st, types.SimpleNamespace(context=ctx(left=99999)), "", 1, None, [])
    assert "deadline_clipped" not in out                         # the deadline did not shorten it


def test_the_executors_timeout_is_the_time_left(clock, tmp_path):
    code = "import time\nif __name__ == '__main__':\n    time.sleep(10)\n    print('done')\n"
    st = {"step": _step(), "step_number": 1, "work_dir": str(tmp_path), "attempts": 1,
          "current_code": EngineerResponse(python_code=code, code_explanation="x")}
    t = time.time()
    out = sd.executor(st, types.SimpleNamespace(context=ctx(left=2, engineer_mode="one_shot")))
    assert out["execution_timed_out"] is True and time.time() - t < 9
    assert out["deadline_clipped"] == [{"step": 1, "attempt": 1, "what": "executor timeout", "clipped_budget_s": 2,
                                        "own_budget_s": 1800}]


# ── review rounds ────────────────────────────────────────────────────────


def test_a_review_round_without_time_for_the_call_is_skipped_and_recorded(clock, tmp_path, monkeypatch):
    from test_workflow import ENG, _models, _run_dir, _state

    _models(monkeypatch)                                         # any model call fails the test
    wd = _run_dir(tmp_path)
    c = ctx(left=500, final_review=True)
    out = review.independent_review(_state(wd, [ENG]), types.SimpleNamespace(context=c))
    assert out["review_rounds_done"] == 2 and out["deadline_events"][0]["what"] == "review round"
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    assert rec["verdict"] == "skipped" and rec["skipped"] == "review skipped: workflow deadline"
    # The skip is on the reviewed step's outcome and in both run records, next to review_unavailable_steps.
    want = [{"round": 1, "after_step": 1, "reason": "workflow deadline", "seconds_left": 500, "seconds_needed": 1830}]
    assert out["step_outcomes"][-1]["review_skipped"] == want
    for name in ("analysis_status.json", "deep_research_run.json"):
        assert json.loads((wd / "logs" / name).read_text())["review_skipped"] == want, name


def _review(monkeypatch, tmp_path, left, reply):
    from test_workflow import ENG, _Scripted, _models, _reply, _run_dir, _state

    rev = _Scripted(_reply(reply))
    _models(monkeypatch, rev=rev)
    wd = _run_dir(tmp_path)
    c = ctx(left=left, final_review=True, review_model="rev", review_fallback_model="rev")
    state = {**_state(wd, [ENG]), "step_summaries": ["s1"]}
    out = review.independent_review(state, types.SimpleNamespace(context=c))
    return out, wd, c, {**state, **out}, rev


def test_a_round_with_time_for_a_fix_inserts_the_fix_step_as_before(clock, tmp_path, monkeypatch):
    from test_workflow import FINDING

    out, wd, c, state, rev = _review(monkeypatch, tmp_path, 5000, FINDING)
    assert out["review_inserted"] is True and out["plan"].sub_tasks[-1].kind == "review"
    assert "deadline_review_unapplied" not in out and (wd / "logs" / "pre_review_1").is_dir()


def test_a_review_alone_whose_verdict_is_ok_completes_as_usual(clock, tmp_path, monkeypatch):
    from test_workflow import NO_FINDING

    out, wd, c, state, rev = _review(monkeypatch, tmp_path, 1000, NO_FINDING)     # the call fits, a fix does not
    assert rev.replies == [] and "deadline_review_unapplied" not in out and not out.get("review_inserted")
    assert dr.route_after_review({**state, "step_index": 2}, types.SimpleNamespace(context=c)) == "__end__"


def test_review_findings_without_time_to_fix_stop_the_run_with_the_findings(clock, tmp_path, monkeypatch):
    from test_workflow import FINDING

    out, wd, c, state, rev = _review(monkeypatch, tmp_path, 1000, FINDING)
    assert rev.replies == []                                     # the review was made
    assert not out.get("review_inserted") and not (wd / "logs" / "pre_review_1").exists()
    entry = out["deadline_review_unapplied"]
    assert entry["round"] == 1 and entry["after_step"] == 1 and entry["findings"][0]["title"] == "exponent sign"
    assert entry["fix_estimate_s"] == 3 * 1800 + 1800 and entry["seconds_left"] == 1000
    rt = types.SimpleNamespace(context=c)
    assert dr.route_after_review(state, rt) == "deadline_stop"
    stop = dr.deadline_stop(state, rt)["deadline_stop"]
    status = json.loads((wd / "logs" / "analysis_status.json").read_text())
    assert status["status"] == "needs_resources" and status["deadline"] is True
    nr = status["needs_resources"]
    assert nr["limit"] == "workflow_deadline" and nr["reason"] == "review findings, no time to fix"
    assert status["review_findings_unapplied"] == [entry] and status["last_completed_step"] == 1
    assert stop["estimate_parts"][0] == {"review_fix_step": 1, "budget_s": 7200}
    assert stop["skipped"][-1]["what"] == "review fix step"
    assert (wd / "q.json").read_text() == '{"q": 4}'              # the step's answer stays
    assert json.loads((wd / "logs" / "review_round_1.json").read_text())["not_applied"] == \
        "review findings, no time to fix"


def test_review_mode_branches(clock):
    assert D.review_mode(ctx(left=1830))[0] == "full"
    assert D.review_mode(ctx(left=1829))[0] == "review_only"
    assert D.review_mode(ctx(left=600))[0] == "review_only"
    assert D.review_mode(ctx(left=599))[0] == "skip"
    assert D.review_mode(PlanContext(main_task="t"))[0] == "full"


# ── restore of a backup ──────────────────────────────────────────────────


def test_restore_skips_unchanged_files_and_survives_unwritable_ones(tmp_path):
    (tmp_path / "data").mkdir()
    schema = tmp_path / "answer.schema.json"
    schema.write_text("{}")
    (tmp_path / "answer.json").write_text('{"q": 1}')
    (tmp_path / "data" / "a.csv").write_text("1\n")
    assert review.backup_outputs(tmp_path, "pre_step_1") == {"files": 3}
    os.chmod(schema, 0o444)                                    # the caller made it read-only; it is unchanged
    (tmp_path / "answer.json").write_text('{"q": 2}')
    (tmp_path / "data" / "b.csv").write_text("new\n")
    res = review.restore_outputs(tmp_path, "pre_step_1")
    assert res == {"restored": 1, "unchanged": 2, "removed": ["data/b.csv"]}
    assert (tmp_path / "answer.json").read_text() == '{"q": 1}'
    # A file that differs and cannot be written is recorded, not raised.
    os.chmod(tmp_path / "answer.json", 0o444)
    os.chmod(tmp_path, 0o555)
    try:
        (tmp_path / "logs" / "pre_step_1" / "files" / "answer.json").write_text('{"q": 3}')
        res = review.restore_outputs(tmp_path, "pre_step_1")
        assert res["errors"] and res["errors"][0]["path"] == "answer.json"
    finally:
        os.chmod(tmp_path, 0o755)
        os.chmod(tmp_path / "answer.json", 0o644)
        os.chmod(schema, 0o644)


def test_the_review_wrappers_keep_their_names(tmp_path):
    (tmp_path / "x.txt").write_text("1")
    assert review._backup_outputs(tmp_path, 1) == {"files": 1}
    assert (tmp_path / "logs" / "pre_review_1" / "list.json").is_file()
    assert review._restore_outputs(tmp_path, 1)["unchanged"] == 1


# ── the deep_research graph ──────────────────────────────────────────────


def _graph(monkeypatch, tmp_path, c, behaviour, clock, names=("s1", "s2", "s3")):
    """Run the deep_research graph with a scripted sub-graph: `behaviour(name, k, wd, n)` returns ("ok" | "cut" |
    "cut_ok", seconds the step takes on the fake clock)."""
    seen, executed = {}, []

    def sub_graph(inp, context=None):
        step, n = inp["step"], inp["step_number"]
        k = seen[step.sub_task] = seen.get(step.sub_task, 0) + 1
        executed.append(step.sub_task)
        how, secs = behaviour(step.sub_task, k, tmp_path, n)
        clock.t += secs
        base = {"step_number": n, "current_code": EngineerResponse(python_code="print(1)", code_explanation="x"),
                "execution_stdout": "ok", "attempts": 1}
        (tmp_path / "data").mkdir(exist_ok=True)
        (tmp_path / "data" / f"out_{n}.csv").write_text(f"{step.sub_task} {how}\n")
        (tmp_path / "codebase").mkdir(exist_ok=True)
        rc = 0 if how in ("ok", "cut_ok") else 1
        (tmp_path / "codebase" / f"step_{n}.log").write_text(
            f"# returncode={rc} timed_out=False elapsed=10.0s\n--- stdout ---\n\n--- stderr ---\n")
        if how == "ok":
            return {**base, "current_step_verdict": StepVerdict(fulfilled=True)}
        return {**base, "deadline_reached": "workflow deadline: no time left",
                "deadline_skipped": [{"what": "attempt", "step": n, "attempt": 2, "why": "no time"}],
                "current_step_verdict": StepVerdict(fulfilled=False, unmet_requirements=["x"], feedback="x")}

    def researcher(inp, context=None):
        executed.append(inp["step"].sub_task)
        return {"step_number": inp["step_number"], "attempts": 1, "current_report": "r",
                "current_step_verdict": StepVerdict(fulfilled=True)}

    monkeypatch.setattr(dr, "self_debug_graph", types.SimpleNamespace(invoke=sub_graph))
    monkeypatch.setattr(dr, "researcher_graph", types.SimpleNamespace(invoke=researcher))
    monkeypatch.setattr(dr, "adaptive_review", lambda state, runtime: {})
    plan = Plan(sub_tasks=[_step(n) for n in names])
    final = build_deep_research_graph().invoke({"plan": plan, "work_dir": str(tmp_path)}, context=c,
                                               config={"recursion_limit": 60})
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    return final, status, executed


def test_a_step_that_cannot_start_stops_the_run_with_a_stop_for_resources(monkeypatch, tmp_path, clock):
    c = ctx(left=6000)
    final, status, executed = _graph(monkeypatch, tmp_path, c, lambda name, k, wd, n: ("ok", 2500), clock)
    # s1 ends at 2500 s (3500 left), s2 at 5000 s (1000 left < 1230): s3 does not start.
    assert executed == ["s1", "s2"]
    assert status["status"] == "needs_resources" and status["deadline"] is True
    assert status["workflow_deadline"] == c.workflow_deadline and status["deadline_reached_at"] == T0 + 5000
    assert status["stopped_at_step"] == 3 and status["halted_at_step"] == 3 and status["last_completed_step"] == 2
    assert status["n_steps"] == 3 and status["n_fulfilled"] == 2 and "workflow deadline" in status["reason"]
    nr = status["needs_resources"]
    assert nr["limit"] == "workflow_deadline" and nr["reason"] == "workflow deadline" and nr["step"] == 3
    assert nr["current"] == 6120 and nr["suggested"] > nr["current"] and nr["unit"] == "s"
    stop = status["deadline_stop"]
    assert stop["status"] == "deadline" and stop["completed_steps"] == [1, 2]
    assert stop["skipped"][-1]["what"] == "step" and stop["skipped"][-1]["step"] == 3
    rec = json.loads((tmp_path / "logs" / "deadline.json").read_text())
    run = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())
    assert rec["status"] == "deadline" and run["status"] == "deadline" and run["deadline_stop"]["stopped_at_step"] == 3
    # The estimate is the step budget of s3: 3 x 2700 s of loops + one 1800 s run.
    assert rec["estimate_s"] == 3 * 2700 + 1800 and rec["estimate_parts"] == [{"step": 3, "budget_s": 9900}]
    # The outputs of the completed steps stay.
    assert (tmp_path / "data" / "out_2.csv").read_text() == "s2 ok\n"


def test_a_step_cut_short_is_rolled_back_unless_its_last_run_exited_0(monkeypatch, tmp_path, clock):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "out_2.csv").write_text("before step 2\n")
    c = ctx(left=50000)
    final, status, executed = _graph(monkeypatch, tmp_path, c,
                                     lambda name, k, wd, n: ("cut" if name == "s2" else "ok", 100), clock)
    assert executed == ["s1", "s2"]
    cut = final["step_outcomes"][-1]["deadline_cut"]
    assert cut["kept"] is False and cut["rolled_back_to"] == "pre_step_2"
    assert (tmp_path / "data" / "out_2.csv").read_text() == "before step 2\n"
    assert status["status"] == "needs_resources" and status["deadline_stop"]["cut_step"]["step"] == 2
    assert status["stopped_at_step"] == 2 and status["halted_at_step"] == 2 and status["last_completed_step"] == 1
    assert {"what": "attempt", "step": 2, "attempt": 2, "why": "no time"} in status["deadline_stop"]["skipped"]
    # The estimate is the step's own budget less the time it used, plus s3's.
    assert status["deadline_stop"]["estimate_parts"][0] == {"step": 2, "unspent_s": 9900 - 100}


def test_a_step_cut_short_after_a_clean_run_keeps_its_outputs(monkeypatch, tmp_path, clock):
    c = ctx(left=50000)
    final, status, executed = _graph(monkeypatch, tmp_path, c,
                                     lambda name, k, wd, n: ("cut_ok" if name == "s2" else "ok", 100), clock)
    cut = final["step_outcomes"][-1]["deadline_cut"]
    assert cut["kept"] is True and (tmp_path / "data" / "out_2.csv").read_text() == "s2 cut_ok\n"
    assert final["step_outcomes"][-1]["fulfilled"] is False


def test_a_redo_that_cannot_start_stops_at_the_deadline(monkeypatch, tmp_path, clock):
    import test_step_redo as R

    c = ctx(left=3000, max_n_attempts=3)

    def sub_graph(inp, context=None):
        n = inp["step_number"]
        if inp["step"].sub_task == "s2":
            R._write_loop(tmp_path, n, 1, compactions=12)            # going in circles: a redo is decided
            clock.t += 2000
            return {"step_number": n, "attempts": 3, "current_code": EngineerResponse(python_code="x",
                                                                                      code_explanation="x"),
                    "execution_stdout": "", "current_step_verdict": StepVerdict(
                        fulfilled=False, unmet_requirements=["x"], feedback="x")}
        return {"step_number": n, "attempts": 1, "current_step_verdict": StepVerdict(fulfilled=True),
                "current_code": EngineerResponse(python_code="x", code_explanation="x"), "execution_stdout": "ok"}

    monkeypatch.setattr(dr, "self_debug_graph", types.SimpleNamespace(invoke=sub_graph))
    monkeypatch.setattr(dr, "adaptive_review", lambda state, runtime: {})
    calls = {"n": 0}
    monkeypatch.setattr(dr, "chat_model", lambda *a, **k: calls.__setitem__("n", calls["n"] + 1))
    plan = Plan(sub_tasks=[_step("s1"), _step("s2"), _step("s3")])
    build_deep_research_graph().invoke({"plan": plan, "work_dir": str(tmp_path)}, context=c,
                                       config={"recursion_limit": 60})
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert calls["n"] == 0                                  # the replanner was never asked
    assert status["status"] == "needs_resources" and status["deadline_stop"]["skipped"][-1]["what"] == "redo"


# ── without a deadline ───────────────────────────────────────────────────


def _forbid(monkeypatch):
    for name in ("now", "remaining", "can_start", "attempt_wall", "run_timeout", "step_context", "review_fits",
                 "stop_record"):
        monkeypatch.setattr(D, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("deadline used")))


def test_without_a_deadline_the_clock_is_never_read(monkeypatch, tmp_path):
    import test_step_redo as R

    _forbid(monkeypatch)
    final, status, executed, _ = R._harness(monkeypatch, tmp_path, R._ctx(),
                                            lambda name, k: "circles" if name == "s2" else "ok")
    assert status["status"] == "complete" and "deadline" not in status
    assert not (tmp_path / "logs" / "deadline.json").exists()
    assert not list((tmp_path / "logs").glob("pre_step_*"))
    assert all("wall_s" not in o for o in final["step_outcomes"])


def test_without_a_deadline_the_prompts_and_budgets_are_those_of_before(monkeypatch, tmp_path):
    from cmbagent_lg.self_debug import loop_engineer as L
    from cmbagent_lg.self_debug.prompts import loop_engineer_instructions

    seen = []
    monkeypatch.setattr(L, "run_loop", lambda loop_ctx, system, *a, **k: (
        seen.append((loop_ctx, system)), {"final_text": "", "stop": "done", "tokens": 0, "wall_s": 1.0})[1])
    st = {"step": _step(), "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}
    for c in (PlanContext(main_task="t", engineer_mode="loop"),
              PlanContext(main_task="t", engineer_mode="loop", workflow_deadline=None)):
        sd._loop_engineer_attempt(st, types.SimpleNamespace(context=c), "", 1, None, [])
    (c1, s1), (c2, s2) = seen
    assert s1 == s2 and c1 == c2
    facts = {"script_path": "codebase/step_1.py", "scratch_dir": "codebase/step_1_scratch", "shell_timeout": 60,
             "shell_timeout_max": 120, "max_lines": 2000, "max_kb": 50, "max_tool_calls": 10, "max_wall_min": 5}
    base = PlanContext(main_task="t", engineer_mode="loop")
    assert loop_engineer_instructions(base, _step(), "", facts) == loop_engineer_instructions(
        PlanContext(main_task="t", engineer_mode="loop", workflow_deadline=None), _step(), "", facts)


def test_without_a_deadline_the_records_are_those_of_before(tmp_path):
    outcomes = [{"step_number": 1, "fulfilled": True}]
    plan = Plan(sub_tasks=[_step()])
    dr._checkpoint(str(tmp_path / "a"), plan, outcomes, ["a"], ctx=PlanContext(main_task="t"))
    dr._checkpoint(str(tmp_path / "b"), plan, outcomes, ["a"], ctx=PlanContext(main_task="t"), deadline=None)
    for name in ("analysis_status.json", "deep_research_run.json"):
        a = json.loads((tmp_path / "a" / "logs" / name).read_text())
        b = json.loads((tmp_path / "b" / "logs" / name).read_text())
        a.pop("updated_at", None), b.pop("updated_at", None)
        assert a == b and "deadline" not in a
    s1, s2 = persistence.analysis_status(plan, outcomes), persistence.analysis_status(plan, outcomes, None, None)
    s1.pop("updated_at"), s2.pop("updated_at")
    assert s1 == s2


def test_a_review_fix_step_cut_short_is_rolled_back_to_the_review_backup(tmp_path, clock):
    (tmp_path / "answer.json").write_text('{"q": 1}')
    review.backup_outputs(tmp_path, "pre_review_1")
    (tmp_path / "answer.json").write_text('{"q": "half-fixed"}')
    fix = Step(sub_task="check the findings", sub_task_agent="engineer", bullet_points=["x"], kind="review")
    state = {"plan": Plan(sub_tasks=[_step(), fix]), "work_dir": str(tmp_path), "review_rounds_done": 1}
    outcome = {"step_number": 2, "fulfilled": False}
    dr._deadline_fields(state, fix, 2, {"deadline_reached": "workflow deadline"}, outcome, clock.t - 50)
    assert outcome["deadline_cut"]["rolled_back_to"] == "pre_review_1" and outcome["wall_s"] == 50
    assert (tmp_path / "answer.json").read_text() == '{"q": 1}'
    # The independent review leaves a step the deadline cut alone (no second restore, no new round).
    st = {**state, "step_index": 3, "step_outcomes": [{"step_number": 1, "fulfilled": True}, outcome]}
    assert review.independent_review(st, types.SimpleNamespace(context=ctx(left=10, final_review=True))) == {}


def test_the_adaptive_review_is_not_asked_when_no_step_can_start(clock, monkeypatch):
    monkeypatch.setattr(dr, "chat_model", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked")))
    st = {"plan": Plan(sub_tasks=[_step("a"), _step("b")]), "step_index": 2,
          "step_outcomes": [{"step_number": 1, "fulfilled": True}], "step_summaries": ["a"]}
    assert "adaptive_review" not in dr.adaptive_review(st, types.SimpleNamespace(context=ctx(left=100)))
    assert dr.route_after_review(st, types.SimpleNamespace(context=ctx(left=100))) == "deadline_stop"


def test_with_a_deadline_not_reached_the_status_says_so(tmp_path, clock):
    outcomes = [{"step_number": 1, "fulfilled": True}, {"step_number": 2, "fulfilled": True}]
    plan = Plan(sub_tasks=[_step("a"), _step("b"), _step("c")])
    c = ctx(left=5000)
    dr._checkpoint(str(tmp_path), plan, outcomes, ["a", "b"], ctx=c)
    st = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert st["status"] == "in_progress" and st["deadline"] is False
    assert st["workflow_deadline"] == c.workflow_deadline and st["last_completed_step"] == 2
    assert "deadline_reached_at" not in st and "stopped_at_step" not in st and "deadline_stop" not in st


def test_the_reviews_checkpoints_keep_the_deadline_fields(tmp_path, clock):
    from test_workflow import ENG, _run_dir, _state

    wd = _run_dir(tmp_path)
    fix = Step(sub_task="check", sub_task_agent="engineer", bullet_points=["x"], kind="review")
    review.backup_outputs(wd, "pre_review_1")
    st = {**_state(wd, [ENG, fix]), "step_index": 3, "review_rounds_done": 1,
          "step_outcomes": [{"step_number": 1, "fulfilled": True}, {"step_number": 2, "fulfilled": False}],
          "step_summaries": ["a", "b"]}
    review.independent_review(st, types.SimpleNamespace(context=ctx(left=50000, final_review=True)))
    status = json.loads((wd / "logs" / "analysis_status.json").read_text())
    assert status["deadline"] is False and "workflow_deadline" in status


def _caller_contract():
    """The caller's `results_contract` module, loaded from the `denario` package found on the path without running
    the package's own imports (which need the caller's whole environment); the test is skipped without one."""
    import importlib.util

    spec = importlib.util.find_spec("denario")
    paths = list(getattr(spec, "submodule_search_locations", None) or []) if spec else []
    files = [Path(p) / "results_contract.py" for p in paths if (Path(p) / "results_contract.py").is_file()]
    if not files:
        pytest.skip("no denario package with results_contract.py on the path")
    mod_spec = importlib.util.spec_from_file_location("_caller_results_contract", files[0])
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    if not hasattr(mod, "needs_resources"):
        pytest.skip(f"the denario package at {files[0].parent} predates the stop for resources (no needs_resources)")
    return mod


def test_a_callers_needs_resources_reader_returns_the_deadline_stops_object(monkeypatch, tmp_path, clock):
    """A caller that stops on status "needs_resources" (Denario's `results_contract.needs_resources`, when it is
    importable) reads the deadline stop's object from a real deadline-stop analysis_status.json."""
    contract = _caller_contract()
    c = ctx(left=6000)
    _graph(monkeypatch, tmp_path, c, lambda name, k, wd, n: ("ok", 2500), clock)
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    needs = contract.needs_resources(status)
    assert needs == status["needs_resources"] and needs["limit"] == "workflow_deadline"
    assert needs["reason"] == "workflow deadline" and needs["step"] == 3 and needs["suggested"] > needs["current"]
    assert "workflow_deadline" in contract.describe_needs_resources(needs)


def test_the_run_records_list_the_budgets_the_deadline_clipped(monkeypatch, tmp_path, clock):
    def sub_graph(inp, context=None):
        n = inp["step_number"]
        clip = [{"step": n, "attempt": 1, "what": "loop wall budget", "clipped_budget_s": 1000, "own_budget_s": 2700}]
        return {"step_number": n, "attempts": 1, "current_step_verdict": StepVerdict(fulfilled=True),
                "current_code": EngineerResponse(python_code="x", code_explanation="x"), "execution_stdout": "ok",
                **({"deadline_clipped": clip} if n == 2 else {})}

    monkeypatch.setattr(dr, "self_debug_graph", types.SimpleNamespace(invoke=sub_graph))
    monkeypatch.setattr(dr, "adaptive_review", lambda state, runtime: {})
    plan = Plan(sub_tasks=[_step("a"), _step("b")])
    final = build_deep_research_graph().invoke({"plan": plan, "work_dir": str(tmp_path)},
                                               context=ctx(left=50000), config={"recursion_limit": 30})
    want = [{"step": 2, "attempt": 1, "what": "loop wall budget", "clipped_budget_s": 1000, "own_budget_s": 2700}]
    assert final["step_outcomes"][1]["deadline_clipped"] == want
    for name in ("analysis_status.json", "deep_research_run.json"):
        rec = json.loads((tmp_path / "logs" / name).read_text())
        assert rec["deadline_clipped"] == want and "review_skipped" not in rec, name
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert status["status"] == "complete" and status["deadline"] is False


def test_without_a_deadline_there_are_no_skip_or_clip_lists():
    assert persistence.deadline_lists([{"step_number": 1, "fulfilled": True}]) == {}
    s = persistence.analysis_status(Plan(sub_tasks=[_step()]), [{"step_number": 1, "fulfilled": True}])
    assert "review_skipped" not in s and "deadline_clipped" not in s


def test_two_review_samples_are_budgeted_one_after_another(clock):
    two = dict(review_samples=2)
    # A whole round with 2 samples: 2 x 600 s of calls + a 900 s fix step + a 330 s run.
    assert D.review_need(ctx(left=10, **two))[1] == 2430
    assert D.review_mode(ctx(left=2430, **two)) == ("full", 2430, 2430, 2)
    # One sample and the fix step fit: the fix step is kept, one sample is made.
    assert D.review_mode(ctx(left=2429, **two))[0::3] == ("full", 1)
    assert D.review_mode(ctx(left=1830, **two))[0::3] == ("full", 1)
    # No fix step fits: as many samples as fit, alone.
    assert D.review_mode(ctx(left=1829, **two))[0::3] == ("review_only", 2)
    assert D.review_mode(ctx(left=1199, **two))[0::3] == ("review_only", 1)
    assert D.review_mode(ctx(left=599, **two))[0::3] == ("skip", 0)
    assert D.review_mode(PlanContext(main_task="t", review_samples=2))[3] == 2


def test_a_round_makes_only_the_samples_that_fit_and_says_so(clock, tmp_path, monkeypatch):
    from test_workflow import ENG, NO_FINDING, _Scripted, _models, _reply, _run_dir, _state

    rev = _Scripted(_reply(NO_FINDING), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    wd = _run_dir(tmp_path)
    c = ctx(left=1000, final_review=True, review_model="rev", review_fallback_model="rev", review_samples=2)
    review.independent_review({**_state(wd, [ENG]), "step_summaries": ["s"]}, types.SimpleNamespace(context=c))
    assert len(rev.replies) == 1                                  # one call made, the second not started
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    assert rec["samples_configured"] == 2 and rec["samples_made"] == 1 and rec["samples_cut"] == "workflow deadline"
    assert len(rec["reviews"]) == 1 and rec["verdict"] == "ok"


def test_without_a_deadline_every_sample_is_made_and_nothing_is_noted(tmp_path, monkeypatch):
    from test_workflow import ENG, NO_FINDING, _Scripted, _models, _reply, _run_dir, _state

    rev = _Scripted(_reply(NO_FINDING), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    wd = _run_dir(tmp_path)
    c = ctx(final_review=True, review_model="rev", review_fallback_model="rev", review_samples=2)
    review.independent_review({**_state(wd, [ENG]), "step_summaries": ["s"]}, types.SimpleNamespace(context=c))
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    assert rev.replies == [] and len(rec["reviews"]) == 2 and "samples_made" not in rec


# ── a cut step goes back to its latest clean run (`deadline.keep_clean_run`) ──


def _ran(wd, n, rc):
    (wd / "codebase").mkdir(exist_ok=True)
    (wd / "codebase" / f"step_{n}.log").write_text(f"# returncode={rc} timed_out={rc != 0} elapsed=5.0s\n")


def _cut(wd, step, n, state_extra=None, clock=None):
    state = {"plan": Plan(sub_tasks=[_step("s1"), step] if n == 2 else [step]), "work_dir": str(wd),
             **(state_extra or {})}
    outcome = {"step_number": n, "fulfilled": False, "reason": "the evaluator's reason"}
    dr._deadline_fields(state, step, n, {"deadline_reached": "workflow deadline"}, outcome, D.now() - 10)
    return outcome


def test_a_cut_after_an_earlier_clean_attempt_restores_that_attempts_outputs(tmp_path, clock):
    from cmbagent_lg.workflow.review import backup_outputs

    (tmp_path / "data").mkdir()
    backup_outputs(tmp_path, "pre_step_1")                            # before the step: no answer
    (tmp_path / "answer.json").write_text('{"q": 1}')
    (tmp_path / "data" / "report.md").write_text("report of attempt 1")
    assert D.keep_clean_run(tmp_path, 1, 1)["name"] == "post_run_1_1"
    # Attempt 2 edits, its run is killed, and it leaves a half-written answer.
    (tmp_path / "answer.json").write_text('{"q": "half')
    (tmp_path / "data" / "partial.tmp").write_text("x")
    _ran(tmp_path, 1, -15)
    out = _cut(tmp_path, _step("s1"), 1)
    cut = out["deadline_cut"]
    assert cut["kept"] is True and cut["from_attempt"] == 1 and cut["restored_from"] == "post_run_1_1"
    assert (tmp_path / "answer.json").read_text() == '{"q": 1}' and not (tmp_path / "data" / "partial.tmp").exists()
    assert (tmp_path / "data" / "report.md").read_text() == "report of attempt 1"
    assert out["fulfilled"] is False and out["reason"] == "the evaluator's reason"


def test_a_cut_without_a_clean_run_rolls_back_to_before_the_step(tmp_path, clock):
    from cmbagent_lg.workflow.review import backup_outputs

    (tmp_path / "answer.json").write_text("before")
    backup_outputs(tmp_path, "pre_step_1")
    (tmp_path / "answer.json").write_text("broken")
    _ran(tmp_path, 1, 1)
    cut = _cut(tmp_path, _step("s1"), 1)["deadline_cut"]
    assert cut["kept"] is False and cut["rolled_back_to"] == "pre_step_1"
    assert (tmp_path / "answer.json").read_text() == "before"


def test_a_cut_whose_current_run_is_clean_keeps_its_outputs(tmp_path, clock):
    (tmp_path / "answer.json").write_text("attempt 1")
    D.keep_clean_run(tmp_path, 1, 1)
    (tmp_path / "answer.json").write_text("attempt 2, clean")
    _ran(tmp_path, 1, 0)
    cut = _cut(tmp_path, _step("s1"), 1)["deadline_cut"]
    assert cut["kept"] is True and "restored_from" not in cut
    assert (tmp_path / "answer.json").read_text() == "attempt 2, clean"


def test_a_cut_review_fix_step_goes_back_to_the_review_backup_even_after_a_clean_run(tmp_path, clock):
    """A fix step's clean run was rejected or never judged by the step evaluator: it does not stand at the deadline
    (`tests/test_fix_guard.py` has the rest of the rule)."""
    from cmbagent_lg.workflow.review import backup_outputs

    fix = Step(sub_task="check the findings", sub_task_agent="engineer", bullet_points=["x"], kind="review")
    (tmp_path / "answer.json").write_text("before the review")
    backup_outputs(tmp_path, "pre_review_1")
    (tmp_path / "answer.json").write_text("fixed once")
    D.keep_clean_run(tmp_path, 2, 1)
    (tmp_path / "answer.json").write_text("half fixed again")
    _ran(tmp_path, 2, 1)
    cut = _cut(tmp_path, fix, 2, {"review_rounds_done": 1})["deadline_cut"]
    assert cut["rolled_back_to"] == "pre_review_1" and (tmp_path / "answer.json").read_text() == "before the review"
    assert [x["version"] for x in cut["not_kept"]] == ["post_run_2_1"]
    D.forget_clean_runs(tmp_path, 2)
    (tmp_path / "answer.json").write_text("half fixed again")
    cut = _cut(tmp_path, fix, 2, {"review_rounds_done": 1})["deadline_cut"]
    assert cut["rolled_back_to"] == "pre_review_1" and (tmp_path / "answer.json").read_text() == "before the review"


def test_only_the_latest_snapshot_of_a_step_is_kept(tmp_path):
    (tmp_path / "answer.json").write_text("1")
    D.keep_clean_run(tmp_path, 1, 1)
    time.sleep(0.01)
    D.keep_clean_run(tmp_path, 1, 2)
    D.keep_clean_run(tmp_path, 2, 1)
    assert D.clean_runs(tmp_path, 1) == ["post_run_1_2"] and D.clean_runs(tmp_path, 2) == ["post_run_2_1"]


def test_the_loop_and_the_executor_copy_clean_runs_only_with_a_deadline(tmp_path, clock):
    from cmbagent_lg.self_debug import loop_engineer as L

    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_1.py").write_text(
        "import os\nif __name__ == '__main__':\n    open('answer.json', 'w').write('1')\n    print('ok')\n")
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "out", "codebase/step_1.py", shell_timeout=30, shell_timeout_max=60,
                  attempt=3)
    b.shell("python codebase/step_1.py")
    assert D.clean_runs(tmp_path, 1) == []                        # no deadline: no snapshot
    b.copy_clean_runs = True
    b.shell("FORCE_RUN=1 python codebase/step_1.py")
    assert D.clean_runs(tmp_path, 1) == ["post_run_1_3"]
    D.forget_clean_runs(tmp_path, 1)
    code = (tmp_path / "codebase" / "step_1.py").read_text()
    st = {"step": _step(), "step_number": 1, "work_dir": str(tmp_path), "attempts": 2,
          "current_code": EngineerResponse(python_code=code, code_explanation="x")}
    sd.executor(st, types.SimpleNamespace(context=ctx(engineer_mode="one_shot")))
    assert D.clean_runs(tmp_path, 1) == []
    sd.executor(st, types.SimpleNamespace(context=ctx(left=50000, engineer_mode="one_shot")))
    assert D.clean_runs(tmp_path, 1) == ["post_run_1_2"]
