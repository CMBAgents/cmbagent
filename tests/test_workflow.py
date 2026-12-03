"""The workflow layer (`cmbagent_lg/workflow/`): the router and its one-step `single` plan, the per-workflow loop
budgets, the planner's unverified-numbers note and the no-numbers-from-memory rule, the independent review (what it
reads, how its findings become a step, when it runs), and the accounts carried from one step's loop to the next.
No outside network: models are stubbed, and one test of the review's resends talks to a server it starts on the
loopback interface.

    PYTHONPATH=. python -m pytest tests/test_workflow.py
"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.workflow import budgets, review, router


def ctx(**kw):
    """A context that opted in to the workflow layer (staged unless a test names another workflow)."""
    base = dict(main_task="Compute the quantity Q defined below at x = 0.5 and write q.json.", workflow="staged")
    base.update(kw)
    return PlanContext(**base)


@pytest.fixture(autouse=True)
def _local_execution(monkeypatch):
    """Another test module sets the remote-executor variable at import; these tests run the loop locally."""
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


# ── router ───────────────────────────────────────────────────────────────


def test_a_fixed_workflow_needs_no_model_call(monkeypatch):
    import cmbagent_lg.llms as llms
    monkeypatch.setattr(llms, "chat_model", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    for wf in ("single", "staged", "open"):
        c = router.choose_workflow(ctx(workflow=wf))
        assert c.workflow == wf and "caller" in c.reasons[0]


class _Structured:
    def __init__(self, answer):
        self.answer, self.seen = answer, []

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages, config=None):
        self.seen.append(messages)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_auto_asks_the_router_model_with_task_hint_and_inputs(monkeypatch, tmp_path):
    import cmbagent_lg.llms as llms
    (tmp_path / "table.csv").write_text("a,b\n")
    m = _Structured(router.WorkflowChoice(workflow="single", reasons=["one computation", "named deliverable"]))
    monkeypatch.setattr(llms, "chat_model", lambda *a, **k: m)
    c = router.choose_workflow(ctx(workflow="auto", workflow_hint="the benchmark: one answer file",
                                   input_roots=[str(tmp_path)]))
    assert c.workflow == "single"
    prompt = m.seen[0][0].content
    assert "Compute the quantity Q" in prompt and "the benchmark: one answer file" in prompt and "table.csv" in prompt


def test_a_failed_router_call_falls_back_to_staged(monkeypatch):
    import cmbagent_lg.llms as llms
    monkeypatch.setattr(llms, "chat_model", lambda *a, **k: _Structured(ConnectionError("refused")))
    c = router.choose_workflow(ctx(workflow="auto"))
    assert c.workflow == "staged" and "fallback" in c.reasons[0]


def test_single_plan_and_the_planning_graph_short_cut(monkeypatch):
    from cmbagent_lg import graph as planning_graph
    import cmbagent_lg.planning.nodes as pn
    monkeypatch.setattr(pn, "planner", lambda *a, **k: (_ for _ in ()).throw(AssertionError("planner ran")))
    out = planning_graph.invoke({}, context=ctx(workflow="single"))
    plan = out["current_plan"]
    assert len(plan.sub_tasks) == 1 and plan.sub_tasks[0].sub_task_agent == "engineer"
    assert plan.workflow == "single" and plan.workflow_reasons
    assert "every deliverable" in plan.sub_tasks[0].sub_task


def test_staged_plans_carry_the_workflow():
    p = Plan(sub_tasks=[Step(sub_task="a", sub_task_agent="engineer", bullet_points=[])])
    t = router.tag_plan(p, {"workflow": "open", "workflow_reasons": ["write-up required"]})
    assert t.workflow == "open" and t.workflow_reasons == ["write-up required"]
    assert router.tag_plan(p, {}) is p


def test_the_router_prompt_is_domain_neutral_and_names_the_three_workflows():
    text = router.WORKFLOW_YAML["router"]
    for wf in ("- single:", "- staged:", "- open:"):
        assert wf in text


# ── budgets ──────────────────────────────────────────────────────────────


def test_single_forces_the_loop_and_raises_its_budgets():
    plan = Plan(sub_tasks=[], workflow="single")
    c = budgets.step_context(ctx(), plan)
    assert c.engineer_mode == "loop"
    assert c.engineer_loop_max_wall_s == 5400 and c.engineer_loop_max_tool_calls == 150


def test_budgets_are_a_floor_and_staged_changes_nothing():
    big = ctx(engineer_loop_max_wall_s=9000.0)
    assert budgets.step_context(big, Plan(sub_tasks=[], workflow="single")).engineer_loop_max_wall_s == 9000
    c = ctx()
    assert budgets.step_context(c, Plan(sub_tasks=[], workflow="staged")) is c
    assert budgets.step_context(c, Plan(sub_tasks=[])) is c
    o = budgets.step_context(c, Plan(sub_tasks=[], workflow="open"))
    assert o.engineer_mode == "one_shot" and o.engineer_loop_max_wall_s == 3600


# ── numbers in plans ─────────────────────────────────────────────────────


TASK = ("Interpolate the parameters of Table 2 of the cited paper linearly in log10 Delta between the tabulated "
        "overdensities, with the exponent p = 1.7867, at x = 0, 0.5, 1 and 2.")


def test_a_step_with_recalled_table_values_gets_the_note():
    from cmbagent_lg.planning.plan_numbers import annotate_plan, unsourced_numbers
    s = Step(sub_task="Integrate", sub_task_agent="engineer", bullet_points=[
        "Use the overdensities (200, 300, 400, 800, 1600, 2500, 3200, 5000) of Table 2 with p = 1.7867",
        "write data/step_2_out.npz and codebase/step_3.py"])
    assert unsourced_numbers(s, TASK) == ["200", "300", "400", "800", "1600", "2500", "3200", "5000"]
    plan = annotate_plan(Plan(sub_tasks=[s]), SimpleNamespace(main_task=TASK, planner_append_instructions="", workflow="staged"))
    note = plan.sub_tasks[0].bullet_points[-1]
    assert "200, 300, 400" in note and "not stated in the task" in note and "installed source" in note
    again = annotate_plan(plan, SimpleNamespace(main_task=TASK, planner_append_instructions="", workflow="staged"))
    assert again.sub_tasks[0].bullet_points == plan.sub_tasks[0].bullet_points


def test_numbers_from_the_task_small_integers_and_names_are_not_flagged():
    from cmbagent_lg.planning.plan_numbers import annotate_plan, unsourced_numbers
    s = Step(sub_task="Evaluate at x = 0, 0.5, 1 and 2 with p = 1.7867", sub_task_agent="engineer",
             bullet_points=["save data/x2_grid.npz, run step_2.py, use 4 cores and 8 workers", "tolerance 1e-6"])
    assert unsourced_numbers(s, TASK) == ["1e-6"]
    plan = Plan(sub_tasks=[s])
    assert annotate_plan(plan, SimpleNamespace(main_task=TASK, planner_append_instructions="", workflow="staged")) is plan


def test_planner_and_replanner_are_told_not_to_write_numbers_from_memory():
    from cmbagent_lg.deep_research.prompts import adaptive_replanner_instructions
    from cmbagent_lg.planning.prompts import planner_instructions
    for text in (planner_instructions(ctx(), ""), adaptive_replanner_instructions(ctx())):
        flat = " ".join(text.split())
        assert "numbers from memory into a step" in flat and "installed library whose source" in flat


# ── the independent review ───────────────────────────────────────────────


def _run_dir(tmp_path):
    (tmp_path / "codebase").mkdir(parents=True)
    (tmp_path / "codebase" / "step_1.py").write_text("x = 2\nprint(x ** 2)\n")
    (tmp_path / "codebase" / "step_1_failure_1.py").write_text("old\n")
    (tmp_path / "codebase" / "step_1.log").write_text("4\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "metrics.json").write_text('{"q": 4}')
    (tmp_path / "q.json").write_text('{"q": 4}')
    (tmp_path / "logs").mkdir()
    rows = [{"kind": "model", "text": "I will compute q."},
            {"kind": "tool", "tool": "shell", "args": {"command": "python codebase/step_1.py"}, "output": "4"}]
    (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    (tmp_path / "logs" / "step_1_loop_attempt_1_report.md").write_text("q computed as x squared")
    return tmp_path


def test_review_prompt_holds_task_code_transcript_outputs_and_deliverables(tmp_path):
    wd = _run_dir(tmp_path)
    b = review.collect(wd, ctx(planner_append_instructions="Report q in q.json."))
    text = review.render(b)
    assert "Compute the quantity Q" in text and "Report q in q.json." in text
    assert "1| x = 2" in text and "old" not in text.split("##### CODE")[1].split("#####")[0]
    assert "python codebase/step_1.py" in text and "I will compute q." in text
    assert "data/metrics.json" in text and "=== q.json ===" in text and "x squared" in text
    assert "At most 6 findings" in " ".join(text.split())


def test_review_reply_parsing():
    reply = 'analysis...\n```json\n{"verdict": "findings", "findings": [{"title": "exponent", "evidence": "s.py:2", ' \
            '"action": "fix"}, {"title": "passed", "action": "no action needed"}]}\n```'
    assert review.parse(reply) == {"verdict": "findings", "malformed_entries": 0,
                                   "findings": [{"title": "exponent", "evidence": "s.py:2", "action": "fix"}]}
    assert review.parse("no json here") is None


def _state(tmp_path, steps, fulfilled=True, done=0):
    plan = Plan(sub_tasks=steps, workflow="single")
    return {"plan": plan, "work_dir": str(tmp_path), "step_index": 2,
            "step_outcomes": [{"step_number": 1, "fulfilled": fulfilled}], "review_rounds_done": done}


ENG = Step(sub_task="compute", sub_task_agent="engineer", bullet_points=[])
RES = Step(sub_task="write up", sub_task_agent="researcher", bullet_points=[])


def test_review_runs_after_the_last_engineer_step_only(tmp_path):
    c = ctx()
    assert review._due(_state(tmp_path, [ENG]), c) == 1
    assert review._due(_state(tmp_path, [ENG, RES]), c) == 1              # before the final report
    assert review._due(_state(tmp_path, [ENG, ENG]), c) is None           # another engineer step follows
    assert review._due(_state(tmp_path, [ENG], fulfilled=False), c) is None
    assert review._due(_state(tmp_path, [ENG], done=2), c) is None
    assert review._due(_state(tmp_path, [ENG]), ctx(final_review=False)) is None
    assert review._due(_state(tmp_path, [ENG]), PlanContext(main_task="t")) is None      # the default context


def test_findings_become_the_next_step(tmp_path, monkeypatch):
    calls = []

    def fake(work_dir, c, model_name=None, previous=None):
        calls.append(previous)
        return {"findings": [{"title": "exponent sign", "evidence": "step_1.py:2", "action": "use x**-2"}]}

    monkeypatch.setattr(review, "review_once", fake)
    out = review.independent_review(_state(_run_dir(tmp_path), [ENG, RES]), SimpleNamespace(context=ctx()))
    assert (tmp_path / "logs" / "pre_review_1" / "files" / "q.json").exists()
    assert calls == [None]                                                  # one sample by default, a first review
    steps = out["plan"].sub_tasks
    assert [s.sub_task_agent for s in steps] == ["engineer", "engineer", "researcher"]
    assert any("exponent sign" in b for b in steps[1].bullet_points) and steps[1].kind == "review"
    assert out["plan"].workflow == "single" and out["review_rounds_done"] == 1 and out["review_inserted"]
    rec = json.loads((tmp_path / "logs" / "review_round_1.json").read_text())
    assert rec["findings_sent"][0]["title"] == "exponent sign" and rec["delivered"] == {"q.json": '{"q": 4}', "data/metrics.json": '{"q": 4}'}


def test_the_round_after_a_fix_sees_the_findings_and_the_values_before_the_fix(tmp_path, monkeypatch):
    wd = _run_dir(tmp_path)
    (wd / "logs" / "review_round_1.json").write_text(json.dumps({
        "findings_sent": [{"title": "a factor 1/x is missing", "action": "divide by x"}],
        "delivered": {"q.json": '{"q": 8}'}}))
    seen = []
    monkeypatch.setattr(review, "review_once", lambda w, c, model_name=None, previous=None:
                        seen.append(previous) or {"findings": []})
    review.independent_review({**_state(wd, [ENG]), "review_rounds_done": 1}, SimpleNamespace(context=ctx()))
    assert seen[0] == {"findings": [{"title": "a factor 1/x is missing", "action": "divide by x"}],
                       "delivered": {"q.json": '{"q": 8}'}}
    text = " ".join(review.render(review.collect(wd, ctx()), previous=seen[0]).split())
    assert "THE PREVIOUS REVIEW ROUND" in text and "a factor 1/x is missing" in text and '{"q": 8}' in text
    assert "size and the direction the finding implies" in text and '{"q": 4}' in text
    assert "THE PREVIOUS REVIEW ROUND" not in review.render(review.collect(wd, ctx()))


def test_no_finding_ends_the_reviews(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "review_once", lambda *a, **k: {"findings": [], "verdict": "ok"})
    out = review.independent_review(_state(_run_dir(tmp_path), [ENG]), SimpleNamespace(context=ctx()))
    assert out == {"review_rounds_done": 2}


def test_adaptive_review_lets_the_inserted_step_run():
    from cmbagent_lg.deep_research.nodes import adaptive_review, route_after_review
    plan = Plan(sub_tasks=[ENG, ENG])
    state = {"plan": plan, "step_index": 2, "step_outcomes": [{"fulfilled": True}], "review_inserted": True}
    out = adaptive_review(state, SimpleNamespace(context=ctx()))
    assert out["adaptive_review"] is None and out["review_inserted"] is False
    assert route_after_review({**state, **out}, SimpleNamespace(context=ctx())) == "run_step"


# ── state carried between steps ──────────────────────────────────────────


def test_each_step_loop_gets_the_previous_steps_accounts(tmp_path):
    from cmbagent_lg.self_debug.nodes import _previous_step_accounts
    logs = tmp_path
    (logs / "step_1_loop_attempt_1_report.md").write_text("first try of step 1")
    (logs / "step_1_loop_attempt_2_report.md").write_text("step 1: table read from the installed source, file data/a.npz")
    (logs / "step_2_loop_attempt_1_report.md").write_text("step 2: function f in codebase/step_2.py")
    (logs / "step_3_loop_attempt_1_report.md").write_text("later step")
    text = _previous_step_accounts(logs, 3)
    assert text.index("Step 1:") < text.index("Step 2:")
    assert "data/a.npz" in text and "first try" not in text and "later step" not in text
    assert _previous_step_accounts(logs, 1) == ""


def test_the_loop_prompt_shows_the_accounts():
    from cmbagent_lg.self_debug.prompts import loop_engineer_instructions
    facts = {"script_path": "codebase/step_2.py", "scratch_dir": "s", "shell_timeout": 300, "shell_timeout_max": 600,
             "max_lines": 2000, "max_kb": 50, "max_tool_calls": 100, "max_wall_min": 45}
    step = Step(sub_task="next", sub_task_agent="engineer", bullet_points=[])
    with_acc = loop_engineer_instructions(ctx(), step, "", facts, previous_accounts="Step 1:\nthe facts")
    assert "ACCOUNTS OF THE PREVIOUS STEPS' ENGINEERS" in with_acc and "the facts" in with_acc
    assert "ACCOUNTS OF THE PREVIOUS" not in loop_engineer_instructions(ctx(), step, "", facts)


def test_the_workflow_record_is_written(tmp_path):
    from cmbagent_lg.deep_research.nodes import _write_workflow_record
    _write_workflow_record(str(tmp_path), Plan(sub_tasks=[ENG], workflow="single", workflow_reasons=["r"]), ctx())
    rec = json.loads((tmp_path / "logs" / "workflow.json").read_text())
    assert rec["workflow"] == "single" and rec["engineer_mode"] == "loop"
    assert rec["loop_budgets"]["engineer_loop_max_wall_s"] == 5400


def test_a_review_step_runs_with_capped_budgets():
    plan = Plan(sub_tasks=[], workflow="single")
    step = Step(sub_task="check", sub_task_agent="engineer", bullet_points=[], kind="review")
    c = budgets.step_context(ctx(), plan, step)
    assert c.engineer_mode == "loop" and c.engineer_loop_max_tool_calls == 60 and c.engineer_loop_max_wall_s == 1800


# ── the default path is the one of before (review H1, H3, M6) ────────────


# The last commit before the workflow layer existed: the parent of the commit that added `cmbagent_lg/workflow/`.
# A branch name would not do: once the layer is merged into that branch, the comparison is of the code with itself.
BEFORE_THE_WORKFLOW_LAYER = "64073304bed865cd9c9480ef8f794414167596b5"


def _git(*args):
    import subprocess
    root = Path(__file__).resolve().parent.parent
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def _before_the_workflow_layer(path):
    """A file as it was at `BEFORE_THE_WORKFLOW_LAYER`. Skips the test when the clone does not hold that commit (a
    shallow clone, a source archive); a file missing from a commit that is there fails."""
    if _git("cat-file", "-e", BEFORE_THE_WORKFLOW_LAYER + "^{commit}").returncode != 0:
        pytest.skip(f"commit {BEFORE_THE_WORKFLOW_LAYER[:12]} (the last one before the workflow layer) is not in "
                    "this clone: the default prompts cannot be compared with it; fetch the full history to run "
                    "this test")
    r = _git("show", f"{BEFORE_THE_WORKFLOW_LAYER}:{path}")
    assert r.returncode == 0, f"{path} is not in commit {BEFORE_THE_WORKFLOW_LAYER[:12]}: {r.stderr.strip()}"
    return r.stdout


def test_default_context_is_off():
    from cmbagent_lg.workflow import layer_on, review_on
    c = PlanContext(main_task="t")
    assert c.workflow == "off" and c.final_review is None and c.review_samples == 1
    assert not layer_on(c) and not review_on(c)
    assert layer_on(PlanContext(main_task="t", engineer_mode="loop"))
    assert review_on(PlanContext(main_task="t", workflow="auto"))


def test_default_context_makes_no_router_call_and_no_review(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("no model call on the default path")
    monkeypatch.setattr(router, "choose_workflow", boom)
    monkeypatch.setattr(review, "review_once", boom)
    c = PlanContext(main_task="t")
    assert router.route_workflow({}, SimpleNamespace(context=c)) == {}
    assert router.route_after_workflow({}, None) == "planner"
    assert review.independent_review(_state(_run_dir(tmp_path), [ENG]), SimpleNamespace(context=c)) == {}
    plan = Plan(sub_tasks=[ENG])
    assert budgets.step_context(c, plan, ENG) is c


def test_default_planner_and_replanner_prompts_are_those_of_before_the_workflow_layer():
    import yaml
    from cmbagent_lg.deep_research.prompts import adaptive_replanner_instructions
    from cmbagent_lg.planning.prompts import planner_instructions
    from cmbagent_lg.prompt_utils import SafeDict
    old_yaml = _before_the_workflow_layer("cmbagent_lg/planning/templates/planner.yaml")
    old_prompts = _before_the_workflow_layer("cmbagent_lg/deep_research/prompts.py")
    # The pinned commit is the one meant: it has no workflow layer.
    assert _git("ls-tree", "--name-only", BEFORE_THE_WORKFLOW_LAYER, "cmbagent_lg/workflow").stdout.strip() == ""
    c = PlanContext(main_task="Do X.", planner_append_instructions="Write a report.")
    old = yaml.safe_load(old_yaml)["instructions"].format_map(SafeDict(
        main_task=c.main_task, planner_append_instructions=c.planner_append_instructions,
        hardware_constraints=c.hardware_constraints, code_execution_timeout=c.code_execution_timeout,
        maximum_number_of_steps_in_plan=c.maximum_number_of_steps_in_plan,
        recommendations="(none yet — this is the first plan)"))
    assert planner_instructions(c, "") == old
    ns = {}
    exec(compile(old_prompts, "prompts_before_the_workflow_layer", "exec"), ns)
    assert adaptive_replanner_instructions(c) == ns["adaptive_replanner_instructions"](c)
    assert "numbers from memory" in " ".join(planner_instructions(ctx(), "").split())


def test_the_plan_number_note_is_off_by_default():
    from cmbagent_lg.planning.plan_numbers import annotate_plan
    s = Step(sub_task="Fit", sub_task_agent="engineer", bullet_points=["seed 42, 1000 resamples, hold out 20%, 0.05"])
    plan = Plan(sub_tasks=[s])
    assert annotate_plan(plan, PlanContext(main_task="t")) is plan


# ── single keeps the caller's report step (review H2) ────────────────────


DENARIO_LIKE = ("Research idea: ...\n\nThe final step of the plan, carried out by the researcher agent, must be "
                "entirely dedicated to writting the full Results section of the paper or report.")
AGENTS = [("engineer", "Writes code."), ("researcher", "Writes prose.")]


def test_single_keeps_a_final_report_step_when_the_caller_asks_for_one():
    c = ctx(workflow="single", planner_append_instructions=DENARIO_LIKE, available_agents=AGENTS)
    plan = router.single_plan(router.choose_workflow(c), c)
    assert [s.sub_task_agent for s in plan.sub_tasks] == ["engineer", "researcher"]
    assert router.caller_wants_report(c)
    bench = ctx(workflow="single", available_agents=AGENTS)            # a task with its own note, no caller report
    assert [s.sub_task_agent for s in router.single_plan(router.choose_workflow(bench), bench).sub_tasks] == ["engineer"]
    no_writer = ctx(workflow="single", planner_append_instructions=DENARIO_LIKE, available_agents=AGENTS[:1])
    assert len(router.single_plan(router.choose_workflow(no_writer), no_writer).sub_tasks) == 1


def test_the_planning_graph_gives_a_denario_like_caller_a_report_step(monkeypatch):
    from cmbagent_lg import graph as planning_graph
    out = planning_graph.invoke({}, context=ctx(workflow="single", planner_append_instructions=DENARIO_LIKE,
                                                available_agents=AGENTS))
    assert out["current_plan"].sub_tasks[-1].sub_task_agent == "researcher"


# ── a failed review step does not halt the run; the review never raises (review H3, H4) ──


def test_a_failed_review_step_restores_the_outputs_and_lets_the_run_go_on(tmp_path, monkeypatch):
    from cmbagent_lg.deep_research.nodes import route_after_review
    wd = _run_dir(tmp_path)
    monkeypatch.setattr(review, "review_once", lambda *a, **k: {"findings": [{"title": "t", "action": "a"}]})
    out = review.independent_review(_state(wd, [ENG, RES]), SimpleNamespace(context=ctx()))
    plan = out["plan"]
    (wd / "q.json").write_text('{"q": "broken"}')                        # the review step changed the answer
    state = {"plan": plan, "work_dir": str(wd), "step_index": 3, "review_rounds_done": 1,
             "step_outcomes": [{"step_number": 1, "fulfilled": True},
                               {"step_number": 2, "fulfilled": False, "reason": "attempts used up"}]}
    after = review.independent_review(state, SimpleNamespace(context=ctx()))
    assert (wd / "q.json").read_text() == '{"q": 4}'
    last = after["step_outcomes"][-1]
    assert last["fulfilled"] and last["review_step_failed"] and "made equal" in last["reason"]
    assert after["review_rounds_done"] == 2
    assert route_after_review({**state, **after}, SimpleNamespace(context=ctx())) == "run_step"   # the report step


def test_a_review_error_never_ends_the_run(tmp_path, monkeypatch):
    import cmbagent_lg.llms as llms

    class BadRequest(Exception):
        pass

    def bad(*a, **k):
        raise BadRequest("context length exceeded")
    monkeypatch.setattr(llms, "chat_model", lambda *a, **k: SimpleNamespace(invoke=bad))
    rec = review.review_once(_run_dir(tmp_path), ctx())
    assert rec["findings"] == [] and "BadRequest" in rec["error"]
    monkeypatch.setattr(review, "review_once", bad)
    out = review.independent_review(_state(tmp_path, [ENG]), SimpleNamespace(context=ctx()))
    assert out["review_rounds_done"] == 2 and "plan" not in out
    # A review that raised is not "no finding": the reviewed step says that it was not reviewed.
    assert out["review_unavailable"] and out["step_outcomes"][-1]["review_unavailable"]
    assert "BadRequest" in out["step_outcomes"][-1]["review_unavailable_reason"]


def test_review_rounds_survive_a_resume():
    s = _state(Path("/tmp"), [ENG, ENG.model_copy(update={"kind": "review"}), RES], done=0)
    assert review.rounds_done(s) == 1


# ── loop logs of an earlier run are set aside (review M2) ────────────────


def test_an_earlier_runs_loop_logs_are_set_aside(tmp_path):
    from cmbagent_lg.deep_research.nodes import _set_aside_loop_logs
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "step_2_loop_attempt_3_report.md").write_text("old plan's step 2")
    (logs / "review_round_1.json").write_text("{}")
    (logs / "deep_research_run.json").write_text("{}")
    _set_aside_loop_logs(str(tmp_path))
    assert not (logs / "step_2_loop_attempt_3_report.md").exists() and (logs / "deep_research_run.json").exists()
    moved = list(logs.glob("earlier_run_*/step_2_loop_attempt_3_report.md"))
    assert len(moved) == 1


# ── opt-in path fixes (re-check R1, R2, R3) ──────────────────────────────


def _failed_review_state(wd, plan):
    return {"plan": plan, "work_dir": str(wd), "step_index": 3, "review_rounds_done": 1,
            "step_summaries": ["### Step 1 (engineer): compute", "### Step 2 (engineer): code of the failed check"],
            "step_outcomes": [{"step_number": 1, "fulfilled": True},
                              {"step_number": 2, "fulfilled": False, "reason": "attempts used up"}]}


def test_a_failed_review_step_leaves_nothing_of_its_own(tmp_path, monkeypatch):
    wd = _run_dir(tmp_path)
    monkeypatch.setattr(review, "review_once", lambda *a, **k: {"findings": [{"title": "t", "action": "a"}]})
    plan = review.independent_review(_state(wd, [ENG, RES]), SimpleNamespace(context=ctx()))["plan"]
    (wd / "data" / "new_from_failed_step.png").write_bytes(b"png")       # created by the failing check
    (wd / "extra.json").write_text("{}")
    (wd / "q.json").write_text('{"q": "broken"}')
    (wd / "logs" / "step_2_data_manifest.json").write_text(json.dumps(
        {"files": [{"path": "data/new_from_failed_step.png"}]}))
    after = review.independent_review(_failed_review_state(wd, plan), SimpleNamespace(context=ctx()))
    assert not (wd / "data" / "new_from_failed_step.png").exists() and not (wd / "extra.json").exists()
    assert (wd / "q.json").read_text() == '{"q": 4}' and (wd / "data" / "metrics.json").exists()
    assert json.loads((wd / "logs" / "step_2_data_manifest.json").read_text())["files"] == []
    assert "nothing of it is a result" in after["step_summaries"][-1]
    assert sorted(after["step_outcomes"][-1]["review_restore"]["removed"]) == ["data/new_from_failed_step.png", "extra.json"]


def test_without_a_backup_the_findings_are_recorded_not_applied(tmp_path, monkeypatch):
    wd = _run_dir(tmp_path)
    monkeypatch.setattr(review, "_BACKUP_MAX_BYTES", 10)
    monkeypatch.setattr(review, "review_once", lambda *a, **k: {"findings": [{"title": "t", "action": "a"}]})
    out = review.independent_review(_state(wd, [ENG, RES]), SimpleNamespace(context=ctx()))
    assert "plan" not in out and out["review_rounds_done"] == 2
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    assert "more than the 10" in rec["not_applied"] and rec["findings_sent"]


def test_a_failed_review_step_without_a_usable_backup_stays_failed(tmp_path):
    wd = _run_dir(tmp_path)
    plan = Plan(sub_tasks=[ENG, ENG.model_copy(update={"kind": "review"}), RES])
    after = review.independent_review(_failed_review_state(wd, plan), SimpleNamespace(context=ctx()))
    last = after["step_outcomes"][-1]
    assert not last["fulfilled"] and "no usable backup" in last["review_restore_error"]


def test_a_spent_loop_budget_is_an_exhausted_step_not_a_model_failure():
    from cmbagent_lg.deep_research.nodes import _engineer_model_reason, _step_exhausted
    sub = {"loop_step_budget_spent": "used up", "attempts": 2}
    assert _step_exhausted(sub, ENG, ctx(max_n_attempts=6)) and _engineer_model_reason(sub) is None


# ── an empty, cut or unparsable review is a failed review (attempts, fallback, no_verdict) ──


FINDING = '''```json
{"verdict": "findings", "findings": [{"title": "exponent sign", "evidence": "step_1.py:2", "action": "use x**-2"}]}
```'''
NO_FINDING = 'analysis\n```json\n{"verdict": "ok", "findings": []}\n```'
OK = {"verdict": "ok", "findings": [], "malformed_entries": 0}
BUDGET_FIELDS = {"reasoning_budget_tokens": 4000}
THINKING_OFF = {"chat_template_kwargs": {"enable_thinking": False}}


def _reply(text, reason="stop", out=None, reasoning=None):
    from langchain_core.messages import AIMessage
    usage = None
    if out is not None:
        usage = {"input_tokens": 10, "output_tokens": out, "total_tokens": 10 + out,
                 "output_token_details": {"reasoning": reasoning or 0}}
    return AIMessage(text, response_metadata={"finish_reason": reason}, usage_metadata=usage)


class _Scripted:
    """A model that gives its replies in turn (a message, an exception to raise, or a function to call)."""

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def invoke(self, messages, config=None):
        self.prompts.append(messages[0].content)
        r = self.replies.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r() if callable(r) else r


def _models(monkeypatch, **by_name):
    """`chat_model` gives the scripted model of each name; a name without a script is a test error."""
    import cmbagent_lg.llms as llms
    roles = []

    def chat_model(model=None, role="generator", thinking_level=None):
        roles.append(role)
        return by_name[model]
    monkeypatch.setattr(llms, "chat_model", chat_model)
    return roles


@pytest.fixture
def registry(tmp_path_factory, monkeypatch):
    """Point LLM_ENDPOINTS at a registry file and give chat_model a fresh cache."""
    import cmbagent_lg.llms as llms

    def write(reg):
        p = tmp_path_factory.mktemp("registry") / "llm_endpoints.json"
        p.write_text(json.dumps(reg))
        monkeypatch.setenv("LLM_ENDPOINTS", str(p))
        llms.chat_model.cache_clear()
    yield write
    llms.chat_model.cache_clear()


def _http(monkeypatch, replies):
    """Every request of a registry model returns `replies` in turn; the log holds what each request was sent with."""
    from langchain_openai import ChatOpenAI
    calls = []

    def invoke(self, input, config=None, **kwargs):
        calls.append({"extra_body": self.extra_body, "prompt": input[0].content, "timeout": self.request_timeout,
                      "max_retries": self.max_retries, "temperature": self.temperature})
        return replies[len(calls) - 1]
    monkeypatch.setattr(ChatOpenAI, "invoke", invoke)
    return calls


def test_the_reviewer_role_reads_the_critics_reasoning_budget(registry, monkeypatch):
    import cmbagent_lg.llms as llms
    entry = {"base_url": "http://127.0.0.1:1/v1", "max_tokens": 32000}
    registry({"with-critic": {**entry, "thinking": {"critic": BUDGET_FIELDS}},
              "with-reviewer": {**entry, "thinking": {"critic": BUDGET_FIELDS, "reviewer": {"reasoning_budget_tokens": 9000}}},
              "with-neither": {**entry, "thinking": {"coder": BUDGET_FIELDS}}})
    assert llms.chat_model("with-critic", "reviewer").extra_body == BUDGET_FIELDS
    assert llms.chat_model("with-reviewer", "reviewer").extra_body == {"reasoning_budget_tokens": 9000}
    assert llms.chat_model("with-reviewer", "critic").extra_body == BUDGET_FIELDS
    assert llms.chat_model("with-neither", "reviewer").extra_body is None
    assert llms.chat_model("with-critic", "reviewer").temperature == llms.chat_model("with-critic", "critic").temperature
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-used")
    assert llms.chat_model("gemini-3.1-flash-lite", "reviewer").thinking_level == "low"


def test_an_empty_reply_is_asked_again_with_thinking_off(tmp_path, registry, monkeypatch):
    registry({"rev-test": {"base_url": "http://127.0.0.1:1/v1", "max_tokens": 32000, "timeout": 900,
                           "extra_body": {"cache": {"no-store": True}},
                           "thinking": {"critic": BUDGET_FIELDS}, "no_thinking": THINKING_OFF}})
    calls = _http(monkeypatch, [_reply("", "length", out=32000, reasoning=32000), _reply(FINDING, out=180)])
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev-test", engineer_model="rev-test"))
    assert rec["verdict"] == "findings" and rec["findings"][0]["title"] == "exponent sign"
    assert rec["verdict_model"] == "rev-test" and rec["attempts"] == 2 and "error" not in rec
    first, second = rec["attempt_records"]
    assert first == {"kind": "configured", "model": "rev-test", "seconds": first["seconds"], "finish_reason": "length",
                     "reply_chars": 0, "output_tokens": 32000, "reasoning_tokens": 32000, "failure": "empty_reply",
                     "requests": 1}
    assert second["kind"] == "thinking_off" and second["thinking_off"] is True and "failure" not in second
    assert second["finish_reason"] == "stop" and second["output_tokens"] == 180
    # Two requests in all: the review makes its own attempts, the model's own empty-answer retry is not nested in.
    assert len(calls) == 2
    everywhere = {"cache": {"no-store": True}}
    assert calls[0]["extra_body"] == {**everywhere, **BUDGET_FIELDS}     # a bounded reasoning budget by default
    assert calls[1]["extra_body"] == {**everywhere, **THINKING_OFF}      # thinking off, in place of the budget
    assert "YOUR PREVIOUS REPLY COULD NOT BE USED" not in calls[0]["prompt"]
    tail = " ".join(calls[1]["prompt"][len(calls[0]["prompt"]):].split())
    assert "It was empty" in tail and "reply with the JSON object alone" in tail
    assert calls[1]["prompt"].startswith(calls[0]["prompt"])
    # Each request is bounded by the review's timeout and is not resent by the client.
    assert [c["timeout"] for c in calls] == [600.0, 600.0] and [c["max_retries"] for c in calls] == [0, 0]


def test_two_failures_then_the_fallback_model_answers(tmp_path, monkeypatch):
    rev = _Scripted(_reply("", "length"), _reply("The check of clause 2 shows {no object here", "stop", out=40))
    fb = _Scripted(_reply(NO_FINDING, out=25))
    roles = _models(monkeypatch, rev=rev, fb=fb)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", review_fallback_model="fb"))
    assert rec["verdict"] == "ok" and rec["findings"] == [] and rec["verdict_model"] == "fb" and rec["model"] == "rev"
    assert [(a["kind"], a["model"], a.get("failure")) for a in rec["attempt_records"]] == [
        ("configured", "rev", "empty_reply"), ("thinking_off", "rev", "no_findings_block"), ("fallback", "fb", None)]
    assert rec["attempt_records"][1]["thinking_off"] is False            # no registry entry: nothing to switch off
    assert "no object here" in rec["attempt_records"][1]["reply"]
    assert rec["attempts"] == 3 and set(roles) == {"reviewer"}
    assert "YOUR PREVIOUS REPLY" in rev.prompts[1] and "YOUR PREVIOUS REPLY" not in fb.prompts[0]


def test_the_engineers_model_is_the_fallback_unless_it_is_the_reviews_own():
    assert review.fallback_model(ctx(review_model="rev", engineer_model="eng"), "rev") == "eng"
    assert review.fallback_model(ctx(review_model="rev", engineer_model="eng", review_fallback_model="fb"), "rev") == "fb"
    assert review.fallback_model(ctx(engineer_model="eng"), "eng") is None
    assert review.fallback_model(ctx(engineer_model="eng", review_fallback_model="eng"), "eng") is None


def test_a_cut_reply_and_an_object_that_is_no_findings_block_are_failures(tmp_path, monkeypatch):
    cut = 'analysis {"note": 1} ... ```json\n{"verdict": "findings", "findings": [{"title": "t", "action": "a'
    rev = _Scripted(_reply(cut, "length", out=32000), _reply('{"error": "the request was refused"}'))
    _models(monkeypatch, rev=rev)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", engineer_model="rev"))
    assert [a["failure"] for a in rec["attempt_records"]] == ["cut_at_output_limit", "no_findings_block"]
    assert rec["verdict"] == "no_verdict" and rec["verdict_model"] is None and rec["findings"] == []
    assert "configured (rev): cut_at_output_limit" in rec["error"] and "thinking_off (rev)" in rec["error"]
    assert review.parse('{"error": "x"}') is None and review.parse('{"verdict": "findings"}') is None
    assert review.parse('{"verdict": "ok", "findings": []}') == OK
    # "ok" needs both the verdict and the empty list: neither alone is a verdict.
    assert review.parse('{"verdict": "ok"}') is None and review.parse('{"findings": []}') is None


def test_an_attempt_without_a_reply_in_time_is_abandoned(tmp_path, monkeypatch):
    import threading
    import time
    release = threading.Event()

    def hang():
        release.wait(30)
        return _reply(NO_FINDING)
    rev, fb = _Scripted(hang), _Scripted(_reply(FINDING))
    _models(monkeypatch, rev=rev, fb=fb)
    t0 = time.time()
    try:
        rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", review_fallback_model="fb",
                                                         review_call_timeout_s=0.3))
    finally:
        release.set()
    assert time.time() - t0 < 10
    first, second = rec["attempt_records"]
    assert first["failure"] == "timeout" and "0.3 s" in first["detail"] and 0.2 < first["seconds"] < 5
    # Nothing can turn this model's thinking off, so the same slow request is not made again: the fallback is next.
    assert second["kind"] == "fallback" and rec["verdict_model"] == "fb" and rec["verdict"] == "findings"
    assert len(rev.prompts) == 1


def test_a_server_error_early_in_an_attempt_is_sent_once_more_a_late_one_is_not(tmp_path, monkeypatch):
    import cmbagent_lg.llms as llms

    class ServerError(Exception):
        pass
    monkeypatch.setattr(llms, "transient_model_errors", lambda: (ServerError,))
    monkeypatch.setattr(llms, "TRANSIENT_RETRY_PAUSE_S", 0.01)
    rev = _Scripted(ServerError("503"), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", engineer_model="rev"))
    assert rec["verdict"] == "ok" and rec["attempts"] == 1 and len(rev.prompts) == 2
    monkeypatch.setattr(llms, "TRANSIENT_RETRY_PAUSE_S", 400.0)          # the pause would pass half of the 600 s
    late = _Scripted(ServerError("503"), _reply(NO_FINDING))
    _models(monkeypatch, rev=late)
    rec = review.review_once(_run_dir(tmp_path / "second"), ctx(review_model="rev", engineer_model="rev"))
    assert rec["verdict"] == "no_verdict" and len(late.prompts) == 1
    assert rec["attempt_records"][0]["failure"] == "error" and "ServerError" in rec["attempt_records"][0]["detail"]


def test_after_a_timeout_a_model_whose_thinking_can_be_turned_off_is_asked_again(registry):
    registry({"rev-test": {"base_url": "http://127.0.0.1:1/v1", "no_thinking": THINKING_OFF},
              "plain-test": {"base_url": "http://127.0.0.1:1/v1"}})
    late = {"failure": "timeout"}
    assert review._same_model_again(late, "rev-test") and not review._same_model_again(late, "plain-test")
    assert not review._same_model_again(late, "not-in-the-registry")
    assert not review._same_model_again({"failure": "error"}, "rev-test")
    assert review._same_model_again({"failure": "empty_reply"}, "plain-test")


def test_a_round_without_a_verdict_is_recorded_flagged_and_the_run_continues(tmp_path, monkeypatch):
    from cmbagent_lg.deep_research.nodes import route_after_review
    from cmbagent_lg.workflow import run_timing
    wd = _run_dir(tmp_path)
    rev = _Scripted(_reply("", "length", out=32000), _reply("", "length", out=32000))
    eng = _Scripted(TimeoutError("the server did not answer"))
    _models(monkeypatch, rev=rev, eng=eng)
    c = ctx(review_model="rev", engineer_model="eng")
    state = _state(wd, [ENG, RES])
    out = review.independent_review(state, SimpleNamespace(context=c))       # never raises
    assert "plan" not in out and out["review_rounds_done"] == 2 and out["review_unavailable"] is True
    last = out["step_outcomes"][-1]
    assert last["fulfilled"] and last["review_unavailable"] and "no review of round 1 gave a verdict" in last["review_unavailable_reason"]
    assert state["step_outcomes"][-1].get("review_unavailable") is None      # the state given is not edited in place
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    assert rec["verdict"] == "no_verdict" and rec["review_unavailable"] and rec["verdict_models"] == []
    assert rec["reviews_failed"] == 1 and rec["findings_sent"] == []
    one = rec["reviews"][0]
    assert one["verdict"] == "no_verdict" and one["verdict_model"] is None and one["attempts"] == 3
    assert [(a["kind"], a["model"], a["failure"]) for a in one["attempt_records"]] == [
        ("configured", "rev", "empty_reply"), ("thinking_off", "rev", "empty_reply"), ("fallback", "eng", "timeout")]
    assert all("seconds" in a for a in one["attempt_records"]) and one["attempt_records"][0]["output_tokens"] == 32000
    assert "TimeoutError" in one["attempt_records"][2]["detail"] and "fallback (eng): timeout" in one["error"]
    # The run record and the status record say so too, and the run goes on to the report step.
    run = json.loads((wd / "logs" / "deep_research_run.json").read_text())
    assert run["outcomes"][-1]["review_unavailable"] is True
    status = json.loads((wd / "logs" / "analysis_status.json").read_text())
    assert status["review_unavailable_steps"] == [1] and status["status"] == "in_progress"
    assert route_after_review({**state, **out, "step_index": 2}, SimpleNamespace(context=c)) == "run_step"
    assert review._due({**state, **out}, c) is None                          # the same attempts are not made again
    run_timing.review_done(c, str(wd), 1.0, out)
    assert json.loads((wd / "logs" / "timing.json").read_text())["review_rounds"][-1]["review_unavailable"] is True


def test_one_answer_among_the_samples_is_a_verdict(tmp_path, monkeypatch):
    replies = iter([{"verdict": "no_verdict", "findings": [], "error": "configured (rev): empty_reply"},
                    {"verdict": "ok", "findings": [], "verdict_model": "fb", "model": "rev"}])
    monkeypatch.setattr(review, "review_once", lambda *a, **k: next(replies))
    out = review.independent_review(_state(_run_dir(tmp_path), [ENG]), SimpleNamespace(context=ctx(review_samples=2)))
    assert out == {"review_rounds_done": 2}
    rec = json.loads((tmp_path / "logs" / "review_round_1.json").read_text())
    assert rec["verdict"] == "ok" and rec["verdict_models"] == ["fb"] and rec["reviews_failed"] == 1
    assert rec["review_unavailable"] is False


def test_the_status_record_of_a_reviewed_run_is_the_one_of_before():
    from cmbagent_lg.persistence import analysis_status
    plan = Plan(sub_tasks=[ENG])
    assert "review_unavailable_steps" not in analysis_status(plan, [{"step_number": 1, "fulfilled": True}])
    flagged = analysis_status(plan, [{"step_number": 1, "fulfilled": True, "review_unavailable": True}])
    assert flagged["review_unavailable_steps"] == [1] and flagged["status"] == "complete"


def test_the_review_settings_have_defaults():
    c = PlanContext(main_task="t")
    assert c.review_fallback_model is None and c.review_call_timeout_s == 600.0
    assert review._call_timeout(ctx(review_call_timeout_s=None)) is None and review._call_timeout(ctx()) == 600.0


# ── a reply that states findings is never read as "ok" ───────────────────


E = '"evidence": "step_1.py:2"'
# Replies that the review once read as "ok" although each states a finding or cannot be read.
STRINGS = '```json\n{"verdict": "findings", "findings": ["step_1.py:2 computes x**2 where the task defines x**-2"]}\n```'
EMPTY_LIST = ('The exponent has the wrong sign in step_1.py line 2, so q.json is wrong.\n'
              '```json\n{"verdict": "findings", "findings": []}\n```')
OK_THEN_UNPARSABLE = ('```json\n{"verdict": "ok", "findings": []}\n```\nOn a second reading the exponent is wrong.\n'
                      '```json\n{"verdict": "findings", "findings": [{"title": "wrong sign in "x ** 2"", '
                      '"action": "use x ** -2"}]}\n```')
ECHO_THEN_CUT = ('The instruction says: with no finding, the object is {"verdict": "ok", "findings": []}. But '
                 'step_1.py line 2 has the wrong exponent.\n```json\n{"verdict": "findings", "findings": '
                 '[{"title": "exponent sign", "action": "use x ** -2')
NOT_OK = {
    "entries that are not objects": STRINGS,
    "the verdict findings with an empty list": EMPTY_LIST,
    "an ok block, then a last block that does not parse": OK_THEN_UNPARSABLE,
    "the instruction's ok object echoed, then a block cut without a finish reason": ECHO_THEN_CUT,
    "an ok block, then a last block that is cut": '```json\n{"verdict": "ok", "findings": []}\n```\nWait.\n```json\n'
                                                  '{"verdict": "findings", "findings": [{"title": "bug", "action": "fi',
    "the instruction's ok object echoed, then findings in prose":
        'With no finding, the object is {"verdict": "ok", "findings": []}. But here I found a sign error in '
        'step_1.py line 2 that must be fixed.',
    "an object quoted from a file": 'The file out.json holds {"findings": []} which is wrong: the count should be 3.',
    "an ok block, then a remark": '```json\n{"verdict": "ok", "findings": []}\n```\nExcept for the sign in line 2.',
    "an ok block and a findings block": 'The form is {"verdict": "ok", "findings": []}. But:\n```json\n'
                                        '{"verdict": "findings", "findings": [{"title": "t", %s}]}\n```' % E,
    "a trailing comma": '```json\n{"verdict": "findings", "findings": [{"title": "t", %s},]}\n```' % E,
    "a list in place of the object": '```json\n[{"title": "t", %s}]\n```' % E,
    "findings that are not a list": '{"verdict": "findings", "findings": {"title": "t", %s}}' % E,
    "ok with a null list": '{"verdict": "ok", "findings": null}',
    "ok with a list that is not empty": '{"verdict": "ok", "findings": ["the sign in line 2 is wrong"]}',
    "ok with entries that ask for nothing": '{"verdict": "ok", "findings": [{"title": "units", %s, "action": "none"}]}' % E,
    "a finding without evidence": '{"verdict": "findings", "findings": [{"title": "bug", "action": "fix it"}]}',
    "a finding without a title": '{"verdict": "findings", "findings": [{%s, "action": "fix it"}]}' % E,
    "quotes that are not JSON": "{'verdict': 'ok', 'findings': []}",
    "the object inside another": '{"review": {"verdict": "ok", "findings": []}}',
}


@pytest.mark.parametrize("case", sorted(NOT_OK))
def test_a_reply_that_states_findings_or_cannot_be_read_is_never_ok(case):
    parsed, why = review.read_reply(NOT_OK[case])
    assert parsed is None and why and review.parse(NOT_OK[case]) is None


def test_ok_needs_one_block_that_ends_the_reply_and_no_other_object_before_it():
    assert review.parse('{"verdict": "ok", "findings": []}') == OK
    assert review.parse(NO_FINDING) == OK and review.parse(NO_FINDING + "\n\n") == OK
    assert review.parse('analysis\n```json\n{"findings": [], "verdict": "OK"}\n```') == OK
    assert review.parse('```JSON\n{"Verdict": "ok", "FINDINGS": []}') == OK         # keys in any case
    # Another object before the ok block, whatever it holds, is one object too many: the instruction's example,
    # an object quoted from a file, a format field with its format.
    for before in ('The form is {"verdict": "ok", "findings": []}.', 'analysis {"q": 4}', 'it prints f"{x:.3f}"',
                   'an object was closed twice "q": 4}'):
        assert review.read_reply(before + "\n" + NO_FINDING) == (None, review._OBJECT_BRACES), before
    assert review.read_reply(NO_FINDING + "\nNothing else.") == (None, "text follows its ok block")
    assert "disagree" in review.read_reply(NO_FINDING + "\n" + FINDING)[1]
    assert "outside every JSON object" in review.read_reply(OK_THEN_UNPARSABLE)[1]
    assert review.read_reply(EMPTY_LIST)[1] == "its verdict is findings but its list holds no finding"
    assert "none of the 1 entries" in review.read_reply(STRINGS)[1]


def test_a_reply_made_of_fragments_is_given_up_on_quickly():
    import time
    t0 = time.time()
    for text in ('{"a": ' * 40_000, '{"a": "x {b} ' * 20_000, "{" * 200_000, '{"a": "\\q ' * 3000 + "z" * 500_000,
                 '{"a" 1} ' * (review._MAX_FRAGMENTS + 1)):
        assert "opening braces that start no JSON object" in review.read_reply(text + NO_FINDING)[1]
    # Below the bound, quoted code is not in the way of findings; an "ok" after it is not read.
    code = '{"a" 1} d = {"k": [1, 2]} f"{x}" ' * 500
    assert review.parse(code + FINDING)["findings"][0]["title"] == "exponent sign"
    assert review.read_reply(code + NO_FINDING)[1] == review._OBJECT_BRACES
    # Nor are braces that read like no object: pairs without a sign, braces without a partner, a deep nesting.
    for text in ("x^{2} " * 1500, "{}" * 300_000, "}" * 500_000, "{" * 1500 + "}" * 1500, "x " * 500_000 + "} ",
                 ("{ " + "x" * 500) * 1500):
        assert review.parse(text + NO_FINDING) == OK, text[:20]
    for text in ("a: 1 " + "x^{2} " * 1500 + "}", "{" * 1500 + "=" + "}" * 1500, ("{ " + "x" * 500) * 1500 + ": "):
        assert review.read_reply(text + NO_FINDING)[1] == review._OBJECT_BRACES, text[:20]
    assert time.time() - t0 < 20


def test_usable_findings_are_kept_and_the_malformed_entries_counted():
    good = {"title": "exponent sign", "evidence": "step_1.py:2", "action": "use x**-2"}
    reply = "analysis\n```json\n" + json.dumps({"verdict": "findings", "findings": [
        good, "the mean is over the wrong axis", {"title": "no evidence here", "action": "fix"},
        {"title": "units", "evidence": "t.py:3", "action": "No action needed."}]}) + "\n```\nThat is all."
    assert review.parse(reply) == {"verdict": "findings", "findings": [good], "malformed_entries": 2}
    # A usable finding makes the verdict "findings" whatever the block calls itself, in a fence of any kind.
    assert review.parse('```\n{"verdict": "ok", "findings": [%s]}\n```' % json.dumps(good))["verdict"] == "findings"
    assert review.parse('```JSON\n{"findings": [%s]}\n```' % json.dumps(good))["findings"] == [good]
    # Of several findings blocks the last one is the reply's; a line break inside a string is read.
    later = {"title": "second reading", "evidence": "step_1.py:2\nprint(x ** 2)"}
    two = FINDING + '\n```json\n{"verdict": "findings", "findings": [{"title": "second reading", ' \
                    '"evidence": "step_1.py:2\nprint(x ** 2)"}]}\n```'
    assert review.parse(two)["findings"] == [later]
    many = json.dumps({"verdict": "findings", "findings": [dict(good, title=f"f{i}") for i in range(9)]})
    assert len(review.parse(many)["findings"]) == review.MAX_FINDINGS


def test_only_a_whole_action_that_asks_for_nothing_is_left_out():
    def entries(action):
        return review.parse(json.dumps({"verdict": "findings", "findings": [
            {"title": "kept", "evidence": "a.py:1", "action": "fix"},
            {"title": "units", "evidence": "t.py:3", "action": action}]}))["findings"]
    for nothing in ("no action", "No action needed.", "None", "none required", "Nothing to change", "no further action"):
        assert [f["title"] for f in entries(nothing)] == ["kept"], nothing
    for asks in ("None of the outputs can be trusted; recompute", "No action on the table, but recompute the mean",
                 "nothing to change in step 1; step 2 must divide by x"):
        assert [f["title"] for f in entries(asks)] == ["kept", "units"], asks


def _review_node(tmp_path, monkeypatch, *replies, **kw):
    rev = _Scripted(*replies)
    _models(monkeypatch, rev=rev)
    wd = _run_dir(tmp_path)
    c = ctx(review_model="rev", engineer_model="rev", **kw)
    state = _state(wd, [ENG, RES])
    out = review.independent_review(state, SimpleNamespace(context=c))
    return rev, out, json.loads((wd / "logs" / "review_round_1.json").read_text())


@pytest.mark.parametrize("reply", [STRINGS, EMPTY_LIST, OK_THEN_UNPARSABLE], ids=["strings", "empty_list", "unparsable"])
def test_a_reply_once_read_as_ok_is_a_failed_attempt_and_the_model_is_asked_again(tmp_path, monkeypatch, reply):
    rev, out, rec = _review_node(tmp_path, monkeypatch, _reply(reply), _reply(FINDING))
    one = rec["reviews"][0]
    assert [(a["kind"], a.get("failure")) for a in one["attempt_records"]] == [
        ("configured", "no_findings_block"), ("thinking_off", None)]
    assert one["attempt_records"][0]["detail"] and one["attempt_records"][0]["reply"]
    # The second attempt is told what was wrong with the first reply.
    assert one["attempt_records"][0]["detail"] in " ".join(rev.prompts[1].split())
    assert rec["verdict"] == "findings" and out["review_inserted"] and out["review_rounds_done"] == 1
    assert out["plan"].sub_tasks[1].kind == "review" and "review_unavailable" not in out


def test_an_echoed_ok_object_before_a_cut_block_is_not_a_verdict(tmp_path, monkeypatch):
    rev, out, rec = _review_node(tmp_path, monkeypatch, _reply("", "length"), _reply(ECHO_THEN_CUT, "stop"))
    assert [a["failure"] for a in rec["reviews"][0]["attempt_records"]] == ["empty_reply", "no_findings_block"]
    assert rec["verdict"] == "no_verdict" and rec["reviews_failed"] == 1 and "plan" not in out
    assert out["review_unavailable"] and out["step_outcomes"][-1]["review_unavailable"]
    # The retry note still holds the literal ok object the reply echoed.
    assert '{"verdict": "ok", "findings": []}' in rev.prompts[1]


def test_malformed_entries_are_recorded_with_the_findings_that_are_kept(tmp_path, monkeypatch):
    reply = '```json\n{"verdict": "findings", "findings": ["a remark", {"title": "exponent sign", %s}]}\n```' % E
    _, out, rec = _review_node(tmp_path, monkeypatch, _reply(reply))
    one = rec["reviews"][0]
    assert one["verdict"] == "findings" and one["malformed_entries"] == 1 and one["attempts"] == 1
    assert one["attempt_records"][0]["malformed_entries"] == 1 and "failure" not in one["attempt_records"][0]
    assert [f["title"] for f in rec["findings_sent"]] == ["exponent sign"] and out["review_inserted"]


# ── "ok" does not depend on how a finding is written ─────────────────────


F1 = {"title": "Inverted ratio", "evidence": "calc.py:12 `r = a / b`; task: 'r is b over a'",
      "action": "swap and rerun"}
F2 = {"title": "Sum over half the range", "evidence": "sum.py:40 `for i in range(n//2)`",
      "action": "sum over the full range"}
OK_BLOCK = '{"verdict": "ok", "findings": []}'
BLOCK = {"verdict": "findings", "findings": [F1]}
J1 = json.dumps(F1)


def _keys_as(fmt):
    text = json.dumps(BLOCK)
    for k in BLOCK:
        text = text.replace(f'"{k}":', fmt.format(k=k))
    return text


# A findings block written so that its keys are not `"verdict":` and `"findings":`.
OTHER_SPELLINGS = {
    "capitalised keys": json.dumps({"Verdict": "findings", "Findings": [F1]}),
    "upper-case keys": json.dumps({"VERDICT": "findings", "FINDINGS": [F1]}),
    "keys with a space": json.dumps({"verdict ": "findings", "findings ": [F1]}),
    "typographic quotes": json.dumps(BLOCK).replace('"', "\u201c"),
    "keys without quotes": '{verdict: "findings", findings: [' + J1 + "]}",
    "escaped quotes": json.dumps(json.dumps(BLOCK))[1:-1],
    "a JSON string of the block": json.dumps(json.dumps(BLOCK)),
    "single quotes": repr(BLOCK),
    "a key at the edge of a fragment": '{"result": "findings": [' + J1 + "]}",
    "a doubled quote before the key": '{""verdict": "findings"}',
    "keys in backticks": _keys_as("`{k}`:"),
    "keys in bold": _keys_as("**{k}**:"),
    "an equals sign": _keys_as('"{k}" ='),
    "a fullwidth colon": _keys_as('"{k}"\uff1a'),
    "character entities": json.dumps(BLOCK).replace('"', "&quot;"),
    "other key names": json.dumps({"verdicts": "findings", "finding": [F1]}),
    "a block that was cut": json.dumps(BLOCK)[:70],
    "a cut block without quotes": '{verdict: "findings", findings: [{title: "Inverted ratio", evidence: "calc.py:1',
    "the end of a block": '"title": "Inverted ratio"}]}',
}
# What a reply may hold besides its ok block, in JSON that is no findings block.
OTHER_OBJECTS = {
    "bare finding objects": J1 + "\n" + json.dumps(F2),
    "a list of finding objects": json.dumps([F1, F2]),
    "findings under another key": json.dumps({"issues": [F1]}),
    "the earlier findings with their status": json.dumps({"previous": [dict(F1, status="not fixed")]}),
    "a findings block in a string": json.dumps({"draft": json.dumps(BLOCK)}),
    "a findings block in another object": json.dumps({"answer": BLOCK}),
    "an analysis as an object": json.dumps({"analysis": "all definitions match"}),
}


@pytest.mark.parametrize("case", sorted(OTHER_SPELLINGS) + sorted(OTHER_OBJECTS))
@pytest.mark.parametrize("ok", [OK_BLOCK, "```json\n" + OK_BLOCK + "\n```"], ids=["bare", "fenced"])
@pytest.mark.parametrize("between", ["\n", "\n\nOn reflection the final answer is:\n\n"], ids=["newline", "prose"])
def test_an_ok_block_after_findings_written_any_other_way_is_not_ok(case, ok, between):
    first = {**OTHER_SPELLINGS, **OTHER_OBJECTS}[case]
    parsed, why = review.read_reply(first + between + ok)
    assert parsed is None and why, case
    assert (review.parse(first) or {}).get("verdict") != "ok"               # nor is it ok alone
    assert (review.parse(ok + between + first) or {}).get("verdict") != "ok"    # nor after the ok block


def test_a_findings_block_is_read_whatever_the_case_of_its_keys():
    entry = {"Title": "Inverted ratio", "EVIDENCE": "calc.py:12", "Action": "swap and rerun", "Line": 12}
    for block in ({"Verdict": "findings", "Findings": [F1]}, {"VERDICT": "FINDINGS", "FINDINGS": [F1]},
                  {"findings ": [F1]}):
        assert review.parse(json.dumps(block)) == {"verdict": "findings", "findings": [F1], "malformed_entries": 0}
    assert review.parse(json.dumps({"Verdict": "findings", "Findings": [entry]}))["findings"] == [
        {"title": "Inverted ratio", "evidence": "calc.py:12", "action": "swap and rerun", "Line": 12}]
    # A quoted key in any case outside a block is a block that was not read.
    assert "outside every JSON object" in review.read_reply('I set "Verdict": "findings".\n' + json.dumps(BLOCK))[1]


def test_a_key_written_twice_never_hides_a_finding():
    def reads(text):
        parsed, why = review.read_reply(text)
        return (parsed["verdict"], parsed["findings"]) if parsed else why
    # The findings of every list are read, wherever the empty one stands and whatever the block calls itself.
    assert reads('{"verdict": "ok", "findings": [%s], "findings": []}' % J1) == ("findings", [F1])
    assert reads('{"verdict": "ok", "findings": [], "findings": [%s]}' % J1) == ("findings", [F1])
    assert reads('{"verdict": "ok", "findings": [], "Findings": [%s]}' % J1) == ("findings", [F1])
    assert reads('{"verdict": "findings", "findings": [%s], "findings": [%s, %s]}' % (J1, J1, json.dumps(F2))) == (
        "findings", [F1, F2])
    # Two verdicts that differ are no verdict.
    different = "its findings block states `verdict` more than once, with different values"
    assert reads('{"verdict": "findings", "findings": [%s], "verdict": "ok", "findings": []}' % J1) == different
    assert reads('{"verdict": "ok", "findings": [], "verdict": "findings", "findings": [%s]}' % J1) == different
    assert reads('{"verdict": "findings", "verdict": "ok", "findings": []}') == different
    assert reads('{"verdict": "findings", "Verdict": "findings", "findings": [%s]}' % J1) == ("findings", [F1])
    # An ok block holds each of its two keys once.
    twice = "its ok block holds a key more than once"
    assert reads('{"verdict": "ok", "findings": [], "findings": []}') == twice
    assert reads('{"verdict": "ok", "verdict": "ok", "findings": []}') == twice
    assert reads('{"verdict": "ok", "findings": [], "findings": null}') == twice


@pytest.mark.parametrize("extra", [
    {"issues": [F1]}, {"checks": [{"title": "recompute r", "evidence": "calc.py:12"}]}, {"draft": BLOCK},
    {"notes": "the ratio at calc.py:12 is inverted; table.csv is wrong"}, {"note": json.dumps(BLOCK)},
    {"open_findings": 2}, {"passed": False}, {"confidence": 0.95, "summary": "all seven checks pass"}, {"notes": ""}],
    ids=["issues", "checks", "draft", "notes", "escaped_block", "count", "flag", "harmless", "empty"])
def test_an_ok_block_holds_no_key_besides_its_two(extra):
    block = json.dumps({"verdict": "ok", "findings": [], **extra})
    assert review.read_reply(block) == (None, "its ok block holds a key besides `verdict` and `findings`")
    assert review.parse("analysis\n```json\n" + block + "\n```") is None
    # The same key beside a finding changes nothing.
    assert review.parse(json.dumps({**BLOCK, **extra}))["findings"] == [F1]


def test_an_ok_block_in_a_list_is_not_ok():
    assert review.read_reply("[" + OK_BLOCK + "]")[1] == "its ok block stands in a list"
    assert review.read_reply("```json\n[\n" + OK_BLOCK)[1] == "its ok block stands in a list"
    assert review.parse("[" + json.dumps(BLOCK) + "]")["findings"] == [F1]


@pytest.mark.parametrize("before", [
    "Verdict: ok, no findings.", "The verdict is ok; the findings list is empty.", "Findings: none.",
    "Verdict: findings: none", "The verdict/findings block follows.",
    "| verdict | findings |\n|---|---|\n| ok | none |"])
def test_the_two_words_in_the_analysis_do_not_fail_an_ok_reply(before):
    # What the analysis says in words is not read, so a clean reply that names both keys is a verdict.
    assert review.parse(before + "\n" + OK_BLOCK) == OK
    assert review.parse(before + "\n```json\n" + OK_BLOCK + "\n```") == OK


# ── braces before an ok block: an object fails the attempt, a formula does not ──


# Braces that read like no object: no quote, colon or equals sign stands between them.
NO_OBJECT = {
    "an exponent": r"The weight \(x^{p-1}\) of the task is the one at step_1.py:12.",
    "a subscript": r"The sum runs over $a_{ij}$ for all i and j, as the task states.",
    "a fraction": r"The estimator $\hat{m} = \frac{1}{n}\sum_i x_i$ at step_1.py:9 matches the task.",
    "nested arguments": r"$\frac{\partial^{2} f}{\partial x_{i}^{2}}$ and $\mathbf{x}_{k_{1}}$ are as defined.",
    "a power of ten": r"The two runs agree to about \(6\times10^{-12}\).",
    "a cube root": r"The radius is r = (3v/4\pi)^{1/3} for a ball of volume v (lines 161, 174).",
    "a set of numbers": "The grid {0, 0.5, 1, 2} is the task's; the loop at line 18 covers it.",
    "a set of names": "The outputs {a.csv, b.csv} were both written.",
    "a set over several lines": "The grid is {0,\n 0.5,\n 1} as stated.",
    "a placeholder": "The file name is built from run_{k}.csv with k from 0 to 9.",
    "a format field": "It prints f'{x}' and then f\"{y}\" for each row.",
    "an empty pair": "The call returns {} when the table is empty, and str.format fills {} in order.",
    "a pair in a pair": "The term {{a} + {b}} is expanded at line 4.",
    "an environment": r"\begin{aligned} y &\le x^{2} \\ z &\le y \end{aligned}",
    "a closing brace alone": "The loop closes with } at line 30 and nothing follows it.",
    "an opening brace alone": "The block that starts with { at line 12 runs to the end of the file",
    "a closing brace far below a colon": "Checked: all seven.\n" + "The values agree with the table. " * 8 + "\n}",
    "an opening brace far above a colon": "{\n" + "The values agree with the table. " * 8 + "\nChecked: all seven.",
    "many formulas": r"$x_{1}$, $x_{2}$, $x^{-1}$, $\sqrt{x}$, $\bar{x}$, $e^{-t}$ " * 40,
}
# Braces that read like an object: a finding written in them, in JSON or not, or anything else with a sign in it.
OBJECT = {
    "a findings object": json.dumps(BLOCK),
    "a finding object": J1,
    "findings under another key": json.dumps({"issues": [F1]}),
    "a Python dict literal": repr(BLOCK),
    "a Python dict assigned": "result = " + repr({"problems": [F1]}),
    "a JSON5 object": '{verdict: "findings", findings: [{title: "Inverted ratio", evidence: "calc.py line 12"}]}',
    "a JSON5 object on several lines": "{\n  verdict: findings,\n  findings: [\n    {title: Inverted ratio}\n  ]\n}",
    "an object with curly double quotes": json.dumps(BLOCK).replace('"', "\u201c"),
    "an object with paired curly quotes": "{\u201cverdict\u201d \u201cfindings\u201d, \u201ctitle\u201d \u201cr\u201d}",
    "an object with curly single quotes": "{\u2018verdict\u2019 \u2018findings\u2019}",
    "an object with equals signs": "{verdict = findings; title = Inverted ratio}",
    "an object with fullwidth colons": "{verdict\uff1a findings, title\uff1a Inverted ratio}",
    "an object in a formula's braces": r"\text{" + json.dumps(BLOCK) + "}",
    "an object around a formula": "{x^{2} title: Inverted ratio}",
    "a formula's braces around a pair with a sign": "{{a} {b {title: Inverted ratio}}}",
    "a format field with its format": 'It prints f"{mean:.3f}".',
    "a dict of numbers": "counts = {1: 4, 2: 9}",
    "an object that was cut": '{"verdict": "findings", "findings": [{"title": "Inverted ratio", "evide',
    "a JSON5 object that was cut": "{\n  verdict: findings,\n  findings: [\n    {\n      title: Inverted ratio",
    "the end of an object": 'evidence: calc.py line 12, action: swap and rerun}]}',
    "the end of an object on its own line": "title: Inverted ratio\n}",
    "an opening brace above a key on the next line": "{\n\n\n    title: Inverted ratio",
    "a sign far along the line of an opening brace": "{ " + "the values agree " * 16 + "title: Inverted ratio",
    "a sign far back on the line of a closing brace": "title: Inverted ratio " + "the values agree " * 16 + "}",
    "an object after formulas": r"$x^{2}$ and $\frac{a}{b}$ hold, but {'title': 'Inverted ratio'}",
}


@pytest.mark.parametrize("case", sorted(NO_OBJECT))
@pytest.mark.parametrize("ok", [OK_BLOCK, "```json\n" + OK_BLOCK + "\n```"], ids=["bare", "fenced"])
def test_braces_that_read_like_no_object_before_an_ok_block_are_not_in_the_way(case, ok):
    assert review.read_reply(NO_OBJECT[case] + "\n\n" + ok) == (OK, ""), case
    assert not review._object_braces(NO_OBJECT[case], len(NO_OBJECT[case]))
    # A findings block after the same analysis is read as before.
    assert review.parse(NO_OBJECT[case] + "\n\n" + json.dumps(BLOCK))["findings"] == [F1]


@pytest.mark.parametrize("case", sorted(OBJECT))
@pytest.mark.parametrize("ok", [OK_BLOCK, "```json\n" + OK_BLOCK + "\n```"], ids=["bare", "fenced"])
@pytest.mark.parametrize("between", ["\n", "\n\nThe weight $x^{p-1}$ is right, so the final answer is:\n\n"],
                         ids=["newline", "formula"])
def test_braces_that_read_like_an_object_before_an_ok_block_fail_the_attempt(case, ok, between):
    parsed, why = review.read_reply(OBJECT[case] + between + ok)
    assert parsed is None and why, case
    assert review._object_braces(OBJECT[case], len(OBJECT[case]))
    # With formulas before it too.
    assert review.parse(r"$a_{i}$ and \(x^{p-1}\) match. " + OBJECT[case] + between + ok) is None


@pytest.mark.parametrize("sign", ['"', "'", ":", "=", "\u201c", "\u201d", "\u2018", "\u2019", "\uff1a", "\uff1d"])
def test_one_sign_between_braces_makes_them_read_like_an_object(sign):
    for plain in ("the grid {0, 0.5, 1}", r"\frac{a}{b}", "{{a} + {b}}", "run_{k}.csv"):
        assert review.parse(plain + "\n" + OK_BLOCK) == OK
        at = plain.index("}")
        inside = plain[:at] + sign + plain[at:]
        assert review.read_reply(inside + "\n" + OK_BLOCK) == (None, review._OBJECT_BRACES), inside
        # The same sign outside the braces is the analysis's own punctuation.
        assert review.parse(sign + " " + plain + " " + sign + "\n" + OK_BLOCK) == OK, plain


def test_a_brace_without_a_partner_counts_with_a_sign_near_it_or_on_its_line():
    far, near = "x" * (review._LONE_BRACE_REACH + 50), "x" * (review._LONE_BRACE_REACH - 50)
    for before, read in (("{ " + far + "\nk: v", OK), ("{ " + near + "\nk: v", None), ("{ " + far + " k: v", None),
                         ("k: v\n" + far + " }", OK), ("k: v\n" + near + " }", None), ("k: v " + far + " }", None),
                         ("k: v\n" + far + " {", OK), ("} " + far + "\nk: v", OK), ("k: v {", OK), ("} k: v", OK),
                         ("{ aaa\n{ bbb\n" + far + "\nk: v", OK), ("{ aaa\n{ bbb\nk: v", None),
                         ("{ {a} {b}\n" + far + "\nk: v", OK), ("{ {a} {b}\nk: v", None),
                         ("k: v\n{a}\n{b} }", None), ("k: v\n" + far + "{a}\n{b} }", OK)):
        assert review.parse(before + "\n" + OK_BLOCK) == read, before[:12] + " ... " + before[-12:]


def test_formulas_in_the_analysis_of_an_ok_reply_need_no_second_attempt(tmp_path, monkeypatch):
    reply = NO_OBJECT["a fraction"] + " " + NO_OBJECT["an exponent"] + "\n\n```json\n" + OK_BLOCK + "\n```"
    rev, out, rec = _review_node(tmp_path, monkeypatch, _reply(reply))
    one = rec["reviews"][0]
    assert one["verdict"] == "ok" and one["attempts"] == 1 and "failure" not in one["attempt_records"][0]
    assert rec["verdict"] == "ok" and len(rev.prompts) == 1 and "review_unavailable" not in out


@pytest.mark.parametrize("case", ["a Python dict literal", "a JSON5 object", "an object with curly double quotes"])
def test_an_object_in_any_spelling_before_an_ok_block_is_asked_again(tmp_path, monkeypatch, case):
    first = r"The weight \(x^{p-1}\) is right. " + OBJECT[case] + "\n\n```json\n" + OK_BLOCK + "\n```"
    rev, out, rec = _review_node(tmp_path, monkeypatch, _reply(first), _reply(FINDING))
    one = rec["reviews"][0]
    assert [(a["kind"], a.get("failure")) for a in one["attempt_records"]] == [
        ("configured", "no_findings_block"), ("thinking_off", None)]
    assert one["attempt_records"][0]["detail"] in " ".join(rev.prompts[1].split())
    assert rec["verdict"] == "findings" and out["review_inserted"]


def test_backslashes_that_are_not_json_escapes_stay_as_written():
    def evidence(written):
        reply = '```json\n{"verdict": "findings", "findings": [{"title": "t", "evidence": "%s"}]}\n```' % written
        return review.parse(reply)["findings"][0]["evidence"]
    # A formula, a path and a pattern whose backslashes were not doubled: read, and unaltered.
    for written in (r"task: $\Omega x^2$; line 4 uses \sigma_k", r"C:\data\x", r"re.sub('\d+\.\s*', s)",
                    r"$\rho \theta \nu$", r"\frac{a}{b} \beta", r"\Omega\\ \alpha", r"line 1\nline 2 uses \alpha",
                    r"\u00e9 and \up", r"\alpha before a string that ends with a backslash \\"):
        assert evidence(written) == written, written
    assert evidence(r"a \"quoted\" name and \alpha") == r'a "quoted" name and \alpha'
    # A block whose backslashes are all JSON escapes is read as JSON.
    assert evidence(r"line 1\nline 2\tx \\alpha \"q\" \u00e9 a\r\n") == 'line 1\nline 2\tx \\alpha "q" \u00e9 a\r\n'
    # Read that way a block is still a findings block, so it disagrees with an ok block after it.
    block = '{"verdict": "findings", "findings": [{"title": "t", "evidence": "C:\\data\\x"}]}'
    assert review.parse(block)["verdict"] == "findings"
    assert "disagree" in review.read_reply(block + "\n" + OK_BLOCK)[1]
    # A string that does not end, or a block that is wrong in another way too, is no block.
    assert review.parse('{"verdict": "findings", "findings": [{"title": "t", "evidence": "\\alpha') is None
    assert review.parse('{"verdict": "findings", "findings": [{"title": "t", "evidence": "\\alpha"},]}') is None
    assert review.parse('{"verdict": "findings", "findings": [{"title": "t", "evidence": "\\') is None


def test_findings_in_another_spelling_before_an_ok_block_fail_the_attempt(tmp_path, monkeypatch):
    first = OTHER_SPELLINGS["typographic quotes"] + "\n\n```json\n" + OK_BLOCK + "\n```"
    rev, out, rec = _review_node(tmp_path, monkeypatch, _reply(first), _reply(FINDING))
    one = rec["reviews"][0]
    assert [(a["kind"], a.get("failure")) for a in one["attempt_records"]] == [
        ("configured", "no_findings_block"), ("thinking_off", None)]
    assert one["attempt_records"][0]["detail"] == review._OBJECT_BRACES
    assert one["attempt_records"][0]["detail"] in " ".join(rev.prompts[1].split())
    assert rec["verdict"] == "findings" and out["review_inserted"]


def test_the_review_prompt_asks_for_the_block_last():
    from cmbagent_lg.workflow.router import WORKFLOW_YAML
    prompt = " ".join(WORKFLOW_YAML["review"].split())
    assert "The block ends the reply" in prompt and "must be a finding in the block" in prompt
    assert "no braces around a quote, a colon or an equals sign" in prompt
    assert review.parse(WORKFLOW_YAML["review_retry"].format(why="x")) is None   # the note alone is not a verdict


# ── resends inside an attempt ────────────────────────────────────────────


def _http_error(cls_name, status, headers=None, message="the request failed"):
    import httpx
    import openai
    req = httpx.Request("POST", "http://127.0.0.1:1/v1/chat/completions")
    if status is None:
        return getattr(openai, cls_name)(request=req)
    return getattr(openai, cls_name)(message, response=httpx.Response(status, request=req, headers=headers or {},
                                                                      json={}), body=None)


@pytest.fixture
def fast_resends(monkeypatch):
    import cmbagent_lg.llms as llms
    monkeypatch.setattr(llms, "TRANSIENT_RETRY_PAUSE_S", 0.01)
    monkeypatch.setattr(review, "RESEND_MIN_PAUSE_S", 0.01)


def test_which_errors_are_sent_again_and_what_wait_a_response_asks_for():
    import httpx

    import cmbagent_lg.llms as llms
    assert llms.resend_reason(_http_error("RateLimitError", 429)) == "rate_limit"
    assert llms.resend_reason(_http_error("APIConnectionError", None)) == "connection"
    assert llms.resend_reason(_http_error("APITimeoutError", None)) == "timeout"
    assert llms.resend_reason(_http_error("InternalServerError", 503)) == "server_error"
    assert llms.resend_reason(httpx.ConnectError("refused")) == "connection"
    assert llms.resend_reason(ConnectionResetError("reset")) == "connection"
    for cls, status in (("BadRequestError", 400), ("AuthenticationError", 401), ("NotFoundError", 404)):
        assert llms.resend_reason(_http_error(cls, status)) is None
    quota = _http_error("RateLimitError", 429)
    quota.code = "insufficient_quota"
    assert llms.resend_reason(quota) is None
    assert llms.resend_reason(TimeoutError("the caller's own bound")) is None and llms.resend_reason(KeyError("x")) is None
    assert llms.retry_after_s(_http_error("RateLimitError", 429, {"retry-after": "7"})) == 7.0
    assert llms.retry_after_s(_http_error("RateLimitError", 429, {"retry-after-ms": "250", "retry-after": "7"})) == 0.25
    assert llms.retry_after_s(_http_error("RateLimitError", 429)) is None
    assert llms.retry_after_s(_http_error("RateLimitError", 429, {"retry-after": "soon"})) is None
    assert llms.retry_after_s(_http_error("RateLimitError", 429, {"retry-after": "-3"})) == 0.0
    from email.utils import formatdate
    import time
    dated = llms.retry_after_s(_http_error("RateLimitError", 429, {"retry-after": formatdate(time.time() + 40, usegmt=True)}))
    assert 30 < dated <= 41
    assert llms.retry_after_s(ValueError("no response")) is None


def test_the_pause_before_a_resend(monkeypatch):
    import cmbagent_lg.llms as llms
    limited = lambda h=None: _http_error("RateLimitError", 429, h)           # noqa: E731
    assert review._resend_pause(limited({"retry-after": "7"}), "rate_limit", 0.2, 600.0) == (7.0, "")
    assert review._resend_pause(limited({"retry-after": "0"}), "rate_limit", 0.2, 600.0) == (review.RESEND_MIN_PAUSE_S, "")
    assert review._resend_pause(limited(), "rate_limit", 0.2, 600.0) == (llms.TRANSIENT_RETRY_PAUSE_S, "")
    # A wait longer than the bound is not cut short: the request is not sent again.
    pause, why = review._resend_pause(limited({"retry-after": "900"}), "rate_limit", 0.2, 6000.0)
    assert pause is None and "900 s" in why and "120 s" in why
    # Nothing is sent again in the second half of the attempt's time; without a bound, the count alone limits.
    pause, why = review._resend_pause(limited({"retry-after": "100"}), "rate_limit", 250.0, 600.0)
    assert pause is None and "second half" in why
    assert review._resend_pause(_http_error("APIConnectionError", None), "connection", 250.0, 600.0)[0] == 30.0
    assert review._resend_pause(_http_error("APIConnectionError", None), "connection", 280.0, 600.0)[0] is None
    assert review._resend_pause(limited({"retry-after": "100"}), "rate_limit", 5000.0, None) == (100.0, "")


def test_one_rate_limit_or_connection_error_does_not_fail_the_attempt(tmp_path, monkeypatch, fast_resends):
    rev = _Scripted(_http_error("RateLimitError", 429, {"retry-after": "0"}, "rate limited"), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", engineer_model="rev"))
    assert rec["verdict"] == "ok" and rec["attempts"] == 1 and len(rev.prompts) == 2 and "error" not in rec
    a = rec["attempt_records"][0]
    assert a["requests"] == 2 and "failure" not in a and "not_resent" not in a
    assert a["resends"] == [{"after": "rate_limit", "error": a["resends"][0]["error"], "at_s": a["resends"][0]["at_s"],
                             "pause_s": 0.0}]
    assert a["resends"][0]["error"].startswith("RateLimitError: ") and "rate limited" in a["resends"][0]["error"]
    # A server that is not reached twice, then answers: two resends, still one attempt.
    down = _http_error("APIConnectionError", None)
    rev = _Scripted(down, down, _reply(FINDING))
    _models(monkeypatch, rev=rev)
    rec = review.review_once(_run_dir(tmp_path / "second"), ctx(review_model="rev", engineer_model="rev"))
    a = rec["attempt_records"][0]
    assert rec["verdict"] == "findings" and rec["attempts"] == 1 and a["requests"] == 3
    assert [r["after"] for r in a["resends"]] == ["connection", "connection"]


def test_a_request_is_sent_again_at_most_twice_then_the_fallback_is_next(tmp_path, monkeypatch, fast_resends):
    limited = _http_error("RateLimitError", 429)
    rev, fb = _Scripted(limited, limited, limited, _reply(NO_FINDING)), _Scripted(_reply(FINDING))
    _models(monkeypatch, rev=rev, fb=fb)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", review_fallback_model="fb"))
    first, second = rec["attempt_records"]
    assert len(rev.prompts) == 3 and first["requests"] == 3 and len(first["resends"]) == 2
    assert first["failure"] == "error" and "RateLimitError" in first["detail"] and "2 times" in first["not_resent"]
    assert second["kind"] == "fallback" and second["requests"] == 1 and rec["verdict_model"] == "fb"


def test_a_long_retry_after_and_an_error_that_does_not_pass_are_not_sent_again(tmp_path, monkeypatch, fast_resends):
    rev = _Scripted(_http_error("RateLimitError", 429, {"retry-after": "900"}), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", engineer_model="rev"))
    a = rec["attempt_records"][0]
    assert rec["verdict"] == "no_verdict" and len(rev.prompts) == 1 and a["requests"] == 1
    assert "900 s" in a["not_resent"] and "resends" not in a and a["failure"] == "error"
    rev = _Scripted(_http_error("AuthenticationError", 401), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    rec = review.review_once(_run_dir(tmp_path / "second"), ctx(review_model="rev", engineer_model="rev"))
    a = rec["attempt_records"][0]
    assert len(rev.prompts) == 1 and a["failure"] == "error" and "not_resent" not in a and "resends" not in a


def test_a_client_that_resends_by_itself_is_not_resent_on_a_rate_limit(tmp_path, monkeypatch, fast_resends):
    import cmbagent_lg.llms as llms
    assert llms.client_resends(SimpleNamespace(max_retries=2)) and llms.client_resends(SimpleNamespace(max_retries=None))
    assert not llms.client_resends(SimpleNamespace(max_retries=0)) and not llms.client_resends(SimpleNamespace())
    for error, requests, why in ((_http_error("RateLimitError", 429), 1, "its client had already sent it again"),
                                 (_http_error("APIConnectionError", None), 1, "its client had already sent it again"),
                                 (_http_error("InternalServerError", 503), 2, None)):
        rev = _Scripted(error, _reply(NO_FINDING))
        rev.max_retries = 2                                   # a provider's client with resends of its own
        _models(monkeypatch, rev=rev)
        rec = review.review_once(_run_dir(tmp_path / type(error).__name__), ctx(review_model="rev", engineer_model="rev"))
        a = rec["attempt_records"][0]
        assert (a["requests"], a.get("not_resent")) == (requests, why) and len(rev.prompts) == requests
        assert rec["verdict"] == ("ok" if requests == 2 else "no_verdict")


def test_an_abandoned_attempt_sends_nothing_more_and_changes_no_record(tmp_path, monkeypatch, fast_resends):
    import threading
    import time
    release, done = threading.Event(), threading.Event()

    def late_error():
        release.wait(30)
        done.set()
        raise _http_error("APIConnectionError", None)
    rev, fb = _Scripted(late_error, _reply(NO_FINDING)), _Scripted(_reply(FINDING))
    _models(monkeypatch, rev=rev, fb=fb)
    try:
        rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", review_fallback_model="fb",
                                                         review_call_timeout_s=0.3))
    finally:
        release.set()
    before = json.dumps(rec, sort_keys=True, default=str)
    assert done.wait(10)
    time.sleep(0.3)                     # the time a resend would have taken
    assert len(rev.prompts) == 1 and json.dumps(rec, sort_keys=True, default=str) == before
    assert rec["attempt_records"][0] == {"kind": "configured", "model": "rev", "failure": "timeout", "requests": 1,
                                         "seconds": rec["attempt_records"][0]["seconds"],
                                         "detail": "no reply within 0.3 s"}


def test_a_registry_model_that_answers_429_once_still_gives_the_verdict(tmp_path, registry, monkeypatch, fast_resends):
    """The real client stack against a server on the loopback interface: 429 once, then a reply."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            seen.append(body["model"])
            if len(seen) == 1:
                code, data, extra = 429, {"error": {"message": "rate limited", "code": 429}}, [("retry-after", "0")]
            else:
                code, extra = 200, []
                data = {"id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": NO_FINDING}}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}}
            raw = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError as e:
        pytest.skip(f"no loopback server here: {e}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        registry({"limited-test": {"base_url": f"http://127.0.0.1:{server.server_address[1]}/v1", "max_tokens": 500}})
        rec = review.review_once(_run_dir(tmp_path), ctx(review_model="limited-test", engineer_model="limited-test"))
    finally:
        server.shutdown()
        server.server_close()
    assert seen == ["limited-test", "limited-test"]
    assert rec["verdict"] == "ok" and rec["attempts"] == 1 and rec["verdict_model"] == "limited-test"
    a = rec["attempt_records"][0]
    assert a["requests"] == 2 and [r["after"] for r in a["resends"]] == ["rate_limit"] and "failure" not in a


# ── records without secrets, the timeout setting, a stale flag, cut replies ──


def test_exception_text_and_replies_are_redacted_in_records_outcomes_and_stderr(tmp_path, monkeypatch, capsys,
                                                                               fast_resends):
    import cmbagent_lg.self_debug.loop_engineer as L
    key = "sk-TESTONLY1234567890abcdef"
    monkeypatch.setenv("REVIEW_TEST_API_KEY", key)
    monkeypatch.setattr(L._Secrets, "_inst", None)
    refused = _http_error("AuthenticationError", 401, message=f"Incorrect API key provided: {key}")
    limited = _http_error("RateLimitError", 429, {"retry-after": "0"}, f"slow down, {key}")
    rev = _Scripted(_reply(f"I looked at it. The key in the script is {key}."), _reply(""))
    fb = _Scripted(limited, refused)
    _models(monkeypatch, rev=rev, fb=fb)
    wd = _run_dir(tmp_path)
    c = ctx(review_model="rev", review_fallback_model="fb")
    try:
        out = review.independent_review(_state(wd, [ENG]), SimpleNamespace(context=c))
        # A reply that gives findings is redacted before it is read: nothing of it reaches the plan either.
        found = _Scripted(_reply(FINDING.replace("step_1.py:2", f"step_1.py:2 holds {key}")))
        _models(monkeypatch, rev=found)
        second = tmp_path / "second"
        with_findings = review.independent_review(_state(_run_dir(second), [ENG]), SimpleNamespace(context=c))
        # An error raised by the review itself is redacted on its way to the outcome.
        monkeypatch.setattr(review, "review_once", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"lost {key}")))
        raised = review.independent_review(_state(_run_dir(tmp_path / "third"), [ENG]), SimpleNamespace(context=c))
    finally:
        L._Secrets._inst = None
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    one = rec["reviews"][0]
    assert [(a["kind"], a["failure"]) for a in one["attempt_records"]] == [
        ("configured", "no_findings_block"), ("thinking_off", "empty_reply"), ("fallback", "error")]
    assert "[redacted]" in one["attempt_records"][0]["reply"] and "[redacted]" in one["reply"]
    assert "[redacted]" in one["attempt_records"][2]["detail"] and "[redacted]" in one["error"]
    assert "[redacted]" in one["attempt_records"][2]["resends"][0]["error"]
    assert "[redacted]" in out["step_outcomes"][-1]["review_unavailable_reason"]
    assert "[redacted]" in raised["step_outcomes"][-1]["review_unavailable_reason"]
    assert "[redacted]" in " ".join(with_findings["plan"].sub_tasks[1].bullet_points)
    texts = [p.read_text() for d in (wd, second, tmp_path / "third") for p in (d / "logs").glob("*.json")]
    texts += [json.dumps(o, default=str) for o in (out, raised)] + [with_findings["plan"].model_dump_json()]
    captured = capsys.readouterr()
    assert len(texts) >= 8 and not any(key in t for t in texts + [captured.err, captured.out])


def test_the_review_timeout_setting_is_checked_when_the_context_is_built():
    for bad in ("abc", "600", float("inf"), float("-inf"), float("nan"), -5, -0.1, True, [600]):
        with pytest.raises(ValueError, match="review_call_timeout_s"):
            PlanContext(main_task="t", review_call_timeout_s=bad)
    for good, bound in ((None, None), (0, None), (0.0, None), (30, 30.0), (0.5, 0.5), (600.0, 600.0)):
        assert review._call_timeout(PlanContext(main_task="t", review_call_timeout_s=good)) == bound
    # A value that became invalid after the context was built gives the default bound: no error, no unbounded call.
    for bad in ("abc", float("inf"), float("nan"), -5, True):
        assert review._call_timeout(SimpleNamespace(review_call_timeout_s=bad)) == 600.0
    assert review._call_timeout(SimpleNamespace()) == 600.0
    assert review._within(lambda: "answered", 1e300) == "answered"          # a bound too large for a thread's join


def test_a_verdict_after_a_resume_clears_the_stale_flag(tmp_path, monkeypatch):
    rev = _Scripted(_reply(""), _reply(""), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    wd = _run_dir(tmp_path)
    c = ctx(review_model="rev", engineer_model="rev")
    state = _state(wd, [ENG])
    first = review.independent_review(state, SimpleNamespace(context=c))
    assert first["review_unavailable"] and first["step_outcomes"][-1]["review_unavailable"]
    assert json.loads((wd / "logs" / "analysis_status.json").read_text())["review_unavailable_steps"] == [1]
    # The resume kept the outcomes and lost the round counter: the review is due again, and this time it answers.
    resumed = {**state, "step_outcomes": first["step_outcomes"], "review_unavailable": True}
    resumed.pop("review_rounds_done")
    assert review._due(resumed, c) == 1
    second = review.independent_review(resumed, SimpleNamespace(context=c))
    assert second["review_unavailable"] is False and second["review_rounds_done"] == 2
    assert second["step_outcomes"] == [{"step_number": 1, "fulfilled": True}]
    assert resumed["step_outcomes"][-1]["review_unavailable"] is True         # the state given is not edited in place
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    assert rec["verdict"] == "ok" and rec["review_unavailable"] is False
    assert rec["earlier_no_verdict"][0]["step_number"] == 1 and "no review of round 1" in rec["earlier_no_verdict"][0]["reason"]
    assert "review_unavailable_steps" not in json.loads((wd / "logs" / "analysis_status.json").read_text())
    run = json.loads((wd / "logs" / "deep_research_run.json").read_text())
    assert "review_unavailable" not in run["outcomes"][-1]
    # With findings the flag goes too, next to the inserted step; a second round without a verdict sets it again.
    monkeypatch.setattr(review, "review_once", lambda *a, **k: {"verdict": "findings", "findings": [
        {"title": "exponent sign", "evidence": "step_1.py:2"}]})
    third = review.independent_review(resumed, SimpleNamespace(context=c))
    assert third["review_inserted"] and third["review_unavailable"] is False
    assert "review_unavailable" not in third["step_outcomes"][-1]
    monkeypatch.setattr(review, "review_once", lambda *a, **k: {"verdict": "no_verdict", "findings": [], "error": "x"})
    again = review.independent_review(resumed, SimpleNamespace(context=c))
    assert again["review_unavailable"] is True and again["step_outcomes"][-1]["review_unavailable"] is True


@pytest.mark.parametrize("meta, cut", [
    ({"finish_reason": "length"}, True), ({"finish_reason": "MAX_TOKENS"}, True),
    ({"finish_reason": "FinishReason.MAX_TOKENS"}, True), ({"stop_reason": "max_tokens"}, True),
    ({"stopReason": "max_tokens"}, True), ({"done_reason": "length"}, True),
    ({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}, True),
    ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}, False),
    ({"status": "completed"}, False), ({"finish_reason": "stop"}, False), ({"stop_reason": "end_turn"}, False),
    ({"finish_reason": None}, False), ({}, False)])
def test_a_reply_cut_at_the_output_limit_is_recognised_in_each_providers_metadata(tmp_path, monkeypatch, meta, cut):
    from langchain_core.messages import AIMessage

    import cmbagent_lg.llms as llms
    msg = AIMessage(NO_FINDING, response_metadata=meta)
    assert llms.cut_at_output_limit(msg) is cut
    # A cut reply is a failed attempt even when it holds a complete block; one without a reason is not known to be cut.
    rev = _Scripted(msg, _reply(FINDING))
    _models(monkeypatch, rev=rev)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", engineer_model="rev"))
    assert rec["attempt_records"][0].get("failure") == ("cut_at_output_limit" if cut else None)
    assert rec["verdict"] == ("findings" if cut else "ok")
    if "incomplete_details" in meta:
        assert rec["attempt_records"][0]["finish_reason"] == meta["incomplete_details"]["reason"]
