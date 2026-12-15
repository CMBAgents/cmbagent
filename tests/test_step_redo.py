"""A step that runs out of budget, with the workflow layer on (`deep_research/exhaustion.py`, `nodes.redo_step`).

A. It is redone: the replanner revises THAT step (the same goal, smaller steps or a simpler approach) and it runs
   again; the later steps are kept; at most `max_step_redos` revisions per goal; the analysis is complete only when
   every step's goal is fulfilled (the failed try leaves the run's outcomes and goes to `logs/redo_history.json`).
B. When the engine's records show a budget too small for the step, the run stops with the terminal status
   `needs_resources` and the budget to raise; a loop that goes in circles is not a resource problem.

The case: a fleet step's loops ran out of budget three times re-reading their script between compactions; the
engine re-planned the remaining steps, they all passed, and the status stayed "halted", so the caller discarded the
results. Without the layer the step is handled as before (`tests/test_replan_on_exhaustion.py`). No model is called:
the sub-graphs, the replanner and the formatter are stubs; the loops' records are written as the loop writes them.

    PYTHONPATH=. python -m pytest tests/test_step_redo.py
"""

import json
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import exhaustion as X
from cmbagent_lg.deep_research import nodes as dr
from cmbagent_lg.deep_research.graph import build_deep_research_graph
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug.schemas import EngineerResponse, StepVerdict
from cmbagent_lg.workflow import review as wf_review


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def _step(name, agent="engineer"):
    return Step(sub_task=name, sub_task_agent=agent, bullet_points=[f"do {name}", "save data/out.csv"])


# ── the decision ─────────────────────────────────────────────────────────


def _loop(stop="tool-call budget", calls=70, compactions=2, runs=1, written=("data/out.csv",), wall=900.0,
          tool_s=40.0, rereads=0):
    return {"stop": stop, "wall_s": wall, "exec_s": tool_s, "exec_share": round(tool_s / wall, 2),
            "model_calls": calls, "runs": runs, "runs_ok": 0, "written": list(written),
            "circles": [] if compactions < 5 and rereads < 3 else ["circling"],
            "progress": bool(runs and written) and compactions < 5 and rereads < 3}


def _ev(loops=(), timeouts=0, killed=0, n_runs=3):
    loops = list(loops)
    return {"step": 2, "code_execution_timeout": 600, "runs": [], "loops": loops, "n_runs": n_runs,
            "timeouts_at_limit": timeouts, "killed_without_traceback": killed,
            "progress": any(lp["progress"] for lp in loops) and sum(1 for lp in loops if lp["circles"]) * 2 <= len(loops),
            "circles": sorted({c for lp in loops for c in lp["circles"]})}


CTX = PlanContext(main_task="t", workflow="staged")


def test_repeated_timeouts_need_more_execution_time():
    d = X.decide(2, _ev([_loop()], timeouts=2), [], CTX, 0)
    assert d["decision"] == "needs_resources"
    assert d["needs_resources"] == {"step": 2, "limit": "code_execution_timeout", "current": 600, "suggested": 1200,
                                    "unit": "s", "evidence": d["needs_resources"]["evidence"]}
    assert "2 of 3 runs" in d["needs_resources"]["evidence"]


def test_kills_without_a_traceback_need_memory(monkeypatch):
    monkeypatch.setattr(X, "memory_gb", lambda: 16.0)
    d = X.decide(2, _ev([_loop()], killed=2), [], CTX, 0)
    assert d["needs_resources"]["limit"] == "memory" and d["needs_resources"]["current"] == 16.0
    assert d["needs_resources"]["suggested"] == 32.0 and d["needs_resources"]["unit"] == "GB"


def test_a_wall_budget_spent_running_code_needs_more_wall_time():
    d = X.decide(2, _ev([_loop(stop="wall-time budget", wall=2700.0, tool_s=2000.0)]), [], CTX, 0)
    assert d["needs_resources"]["limit"] == "engineer_loop_max_wall_s"
    assert d["needs_resources"]["current"] == 2700.0 and d["needs_resources"]["suggested"] == 5400


def test_a_wall_budget_spent_in_model_turns_is_redone():
    d = X.decide(2, _ev([_loop(stop="wall-time budget", wall=2700.0, tool_s=100.0)]), [], CTX, 0)
    assert d["decision"] == "redo"


def test_circles_are_redone_then_halted_not_a_resource_problem():
    circling = _ev([_loop(compactions=12)] * 3)
    assert X.decide(2, circling, [], CTX, 0)["decision"] == "redo"
    assert X.decide(2, circling, [circling], CTX, 1)["decision"] == "redo"
    d = X.decide(2, circling, [circling, circling], CTX, 2)
    assert d["decision"] == "halt" and "not a resource problem" in d["why"]


def test_progress_on_every_try_names_the_budget_that_ended_the_loops():
    tried = _ev([_loop(stop="token budget")])
    d = X.decide(2, tried, [tried, tried], CTX, 2)
    assert d["decision"] == "needs_resources" and d["needs_resources"]["limit"] == "engineer_loop_max_tokens"
    assert d["needs_resources"]["current"] == 6_000_000
    one_without = X.decide(2, tried, [_ev([_loop(runs=0, written=())]), tried], CTX, 2)
    assert one_without["decision"] == "halt"


def test_max_step_redos_is_configurable():
    ev = _ev([_loop(compactions=12)])
    assert X.decide(2, ev, [], PlanContext(main_task="t", workflow="staged", max_step_redos=0), 0)["decision"] == "halt"


def test_the_contract_names_only_known_limits():
    assert set(X.UNITS) == set(X.RESOURCE_LIMITS)


# ── evidence from the records ────────────────────────────────────────────


def _write_loop(wd, n, attempt, **end):
    logs = wd / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    rec = {"t": 1.0, "kind": "end", "stop": "tool-call budget", "model_calls": 73, "compactions": 2,
           "wall_s": 800.0, "tool_s": 20.0, "final_run_s": 0.0, "written": ["costs.txt"], "reread_notes": 0,
           "script_runs": []}
    rec.update(end)
    (logs / f"step_{n}_loop_attempt_{attempt}.jsonl").write_text(
        json.dumps({"t": 0.0, "kind": "start"}) + "\n" + json.dumps(rec) + "\n")


def _write_run(wd, n, name, rc=0, timed_out=False, stderr=""):
    cb = wd / "codebase"
    cb.mkdir(parents=True, exist_ok=True)
    (cb / name).write_text(f"# returncode={rc} timed_out={timed_out} elapsed=12.0000s\n--- stdout ---\n\n"
                           f"--- stderr ---\n{stderr}\n")


def test_evidence_reads_the_loops_and_the_executors_runs(tmp_path):
    step = _step("s2")
    ctx = PlanContext(main_task="t", workflow="staged", code_execution_timeout=600)
    _write_loop(tmp_path, 2, 1, compactions=10)                         # a compaction storm, no run, no file
    _write_loop(tmp_path, 2, 2, script_runs=[{"rc": -9, "timed_out": False, "wall_s": 30, "timeout_s": 300,
                                              "traceback": False, "by": "shell"}],
                written=["data/out.csv", "costs.txt"])
    _write_run(tmp_path, 2, "step_2_failure_1.log", rc=1, timed_out=True)
    _write_run(tmp_path, 2, "step_2.log", rc=-9)
    ev = X.step_evidence(tmp_path, 2, step, ctx)
    assert ev["n_runs"] == 3 and ev["timeouts_at_limit"] == 1 and ev["killed_without_traceback"] == 2
    assert ev["loops"][0]["circles"] and not ev["loops"][0]["progress"]
    assert ev["loops"][1]["written"] == ["data/out.csv"] and ev["loops"][1]["progress"]
    assert ev["progress"] is True and "10 compactions in 73 model calls" in ev["circles"]


# ── end to end through the graph ─────────────────────────────────────────


class _Replanner:
    def __init__(self, text="Replace the step with two smaller steps."):
        self.text, self.calls = text, 0

    def invoke(self, messages, config=None):
        self.calls += 1
        return AIMessage(self.text)


class _Formatter:
    def __init__(self, ctx, names):
        self.ctx, self.names = ctx, names

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages, config=None):
        Dyn = dr._build_dynamic_plan_model(self.ctx.available_agents)
        return Dyn(sub_tasks=[{"sub_task": n, "sub_task_agent": "engineer", "bullet_points": [f"do {n}"]}
                              for n in self.names])


def _harness(monkeypatch, tmp_path, ctx, behaviour, replacement=("s2a", "s2b"), replanner=None):
    """`behaviour(name, k)` -> "ok", or the record kind of a try that runs out of budget ("circles", "timeouts",
    "progress"); k counts the step name's runs."""
    seen = {}
    executed = []

    def sub_graph(inp, context=None):
        step, n, wd = inp["step"], inp["step_number"], tmp_path
        k = seen[step.sub_task] = seen.get(step.sub_task, 0) + 1
        executed.append(step.sub_task)
        how = behaviour(step.sub_task, k)
        base = {"step_number": n, "current_code": EngineerResponse(python_code="print(1)", code_explanation="x"),
                "execution_stdout": "ok"}
        if how == "ok":
            return {**base, "attempts": 1, "current_step_verdict": StepVerdict(fulfilled=True)}
        if how == "circles":
            _write_loop(wd, n, 1, compactions=12)
        elif how == "timeouts":
            _write_run(wd, n, "step_%d_failure_1.log" % n, rc=1, timed_out=True)
            _write_run(wd, n, "step_%d.log" % n, rc=1, timed_out=True)
            _write_loop(wd, n, 1)
        elif how == "progress":
            _write_loop(wd, n, 1, stop="token budget", written=["data/part.csv"],
                        script_runs=[{"rc": 1, "timed_out": False, "wall_s": 5, "timeout_s": 300,
                                      "traceback": True, "by": "final_run"}])
        (wd / "codebase").mkdir(exist_ok=True)
        (wd / "codebase" / f"step_{n}.py").write_text("print('try')\n")
        return {**base, "attempts": context.max_n_attempts, "current_step_verdict": StepVerdict(
            fulfilled=False, unmet_requirements=["the table"], feedback="not yet")}

    def researcher(inp, context=None):
        executed.append(inp["step"].sub_task)
        return {"step_number": inp["step_number"], "attempts": 1, "current_report": "the results",
                "current_step_verdict": StepVerdict(fulfilled=True)}

    replanner = replanner or _Replanner()
    monkeypatch.setattr(dr, "self_debug_graph", types.SimpleNamespace(invoke=sub_graph))
    monkeypatch.setattr(dr, "researcher_graph", types.SimpleNamespace(invoke=researcher))
    monkeypatch.setattr(dr, "adaptive_review", lambda state, runtime: {})
    monkeypatch.setattr(wf_review, "independent_review", lambda state, runtime: {})
    monkeypatch.setattr(dr, "chat_model", lambda *a, **k: replanner)
    monkeypatch.setattr(dr, "_formatter", lambda c: _Formatter(ctx, list(replacement)))
    plan = Plan(sub_tasks=[_step("s1"), _step("s2"), _step("s3", "researcher")])
    final = build_deep_research_graph().invoke({"plan": plan, "work_dir": str(tmp_path)}, context=ctx,
                                               config={"recursion_limit": 80})
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    return final, status, executed, replanner


def _ctx(**kw):
    base = dict(main_task="t", workflow="staged", max_n_attempts=3, maximum_number_of_steps_in_plan=6,
                final_review=False)
    base.update(kw)
    return PlanContext(**base)


def test_an_out_of_budget_step_is_redone_and_the_analysis_completes(monkeypatch, tmp_path):
    ctx = _ctx()
    final, status, executed, replanner = _harness(
        monkeypatch, tmp_path, ctx, lambda name, k: "circles" if name == "s2" else "ok")
    assert executed == ["s1", "s2", "s2a", "s2b", "s3"]
    assert [s.sub_task for s in final["plan"].sub_tasks] == ["s1", "s2a", "s2b", "s3"]
    assert status["status"] == "complete" and status["n_steps"] == 4 and status["all_fulfilled"]
    assert [r["step"] for r in status["redone_steps"]] == [2, 3]
    assert all(r["goal"] == "s2" and r["round"] == 1 for r in status["redone_steps"])
    hist = json.loads((tmp_path / "logs" / "redo_history.json").read_text())
    assert hist[0]["step"] == 2 and hist[0]["replaced_by"] == ["s2a", "s2b"] and hist[0]["outcome"]["fulfilled"] is False
    assert (tmp_path / "codebase" / "step_2_try_1.py").exists()                 # the failed try's script, set aside
    assert (tmp_path / "logs" / "step_2_try_1" / "step_2_loop_attempt_1.jsonl").exists()
    rec = json.loads((tmp_path / "logs" / "step_2_exhaustion_1.json").read_text())
    assert rec["decision"] == "redo" and rec["evidence"]["circles"]
    assert replanner.calls == 1


def test_a_step_that_keeps_going_in_circles_is_redone_twice_then_halts(monkeypatch, tmp_path):
    ctx = _ctx()
    final, status, executed, _ = _harness(monkeypatch, tmp_path, ctx,
                                          lambda name, k: "circles" if name.startswith("s2") else "ok",
                                          replacement=("s2x",))
    assert executed == ["s1", "s2", "s2x", "s2x"]
    assert status["status"] == "halted" and status["halted_at_step"] == 2
    recs = [json.loads((tmp_path / "logs" / f"step_2_exhaustion_{k}.json").read_text()) for k in (1, 2, 3)]
    assert [r["decision"] for r in recs] == ["redo", "redo", "halt"] and [r["try"] for r in recs] == [1, 2, 3]
    assert "needs_resources" not in status


def test_repeated_timeouts_stop_the_run_with_needs_resources(monkeypatch, tmp_path):
    ctx = _ctx(code_execution_timeout=600)
    final, status, executed, replanner = _harness(
        monkeypatch, tmp_path, ctx, lambda name, k: "timeouts" if name == "s2" else "ok")
    assert executed == ["s1", "s2"] and replanner.calls == 0
    assert status["status"] == "needs_resources" and status["halted_at_step"] == 2
    nr = status["needs_resources"]
    assert nr["step"] == 2 and nr["limit"] == "code_execution_timeout" and nr["current"] == 600
    assert nr["suggested"] == 1200 and "execution timeout" in nr["evidence"]


def test_progress_on_every_try_ends_with_the_budget_to_raise(monkeypatch, tmp_path):
    ctx = _ctx()
    final, status, executed, _ = _harness(monkeypatch, tmp_path, ctx,
                                          lambda name, k: "progress" if name.startswith("s2") else "ok",
                                          replacement=("s2x",))
    assert executed == ["s1", "s2", "s2x", "s2x"]
    assert status["status"] == "needs_resources"
    assert status["needs_resources"]["limit"] == "engineer_loop_max_tokens"


def test_without_the_layer_an_out_of_budget_step_is_handled_as_before(monkeypatch, tmp_path):
    ctx = _ctx(workflow="off")
    final, status, executed, replanner = _harness(
        monkeypatch, tmp_path, ctx, lambda name, k: "circles" if name == "s2" else "ok")
    assert executed == ["s1", "s2"] and replanner.calls == 0
    assert status["status"] == "halted"
    o = final["step_outcomes"][-1]
    assert o["exhausted"] is True and not ({"exhaustion", "redo", "needs_resources", "redo_of"} & set(o))
    assert "redone_steps" not in status and "needs_resources" not in status
    assert not list((tmp_path / "logs").glob("step_2_exhaustion_*.json"))


def test_with_adaptive_planning_off_the_step_is_not_redone(monkeypatch, tmp_path):
    ctx = _ctx(adaptive_planning=False)
    final, status, executed, replanner = _harness(
        monkeypatch, tmp_path, ctx, lambda name, k: "circles" if name == "s2" else "ok")
    assert executed == ["s1", "s2"] and status["status"] == "halted" and replanner.calls == 0


def test_a_failed_revision_runs_the_step_again_with_a_note(monkeypatch, tmp_path):
    class Broken(_Replanner):
        def invoke(self, messages, config=None):
            raise RuntimeError("server down")

    final, status, executed, _ = _harness(monkeypatch, tmp_path, _ctx(),
                                          lambda name, k: "circles" if name == "s2" and k == 1 else "ok",
                                          replanner=Broken())
    assert executed == ["s1", "s2", "s2", "s3"]
    redone = final["plan"].sub_tasks[1]
    assert redone.sub_task == "s2" and "ran out of its budget" in redone.bullet_points[-1]
    assert status["status"] == "complete" and status["redone_steps"][0]["goal"] == "s2"


def test_a_loop_record_without_its_runs_reads_what_it_says_of_them(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    rec = {"kind": "end", "stop": "token budget", "model_calls": 74, "compactions": 11, "wall_s": 368.0,
           "tool_s": 2.5, "final_run_s": 0.0, "written": ["costs.txt"], "script_ran_ok": True, "final_runs": 0}
    (logs / "step_6_loop_attempt_1.jsonl").write_text(json.dumps(rec) + "\n")
    ev = X.step_evidence(tmp_path, 6, _step("s6"), CTX)
    assert ev["loops"][0]["runs"] == 1 and ev["circles"] == ["11 compactions in 74 model calls"]
