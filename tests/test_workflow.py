"""The workflow layer (`cmbagent_lg/workflow/`): the router and its one-step `single` plan, the per-workflow loop
budgets, the planner's unverified-numbers note and the no-numbers-from-memory rule, the independent review (what it
reads, how its findings become a step, when it runs), and the accounts carried from one step's loop to the next.
No network: models are stubbed.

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
    reply = 'analysis...\n```json\n{"verdict": "findings", "findings": [{"title": "exponent", "action": "fix"}, ' \
            '{"title": "passed", "action": "no action needed"}]}\n```'
    assert review.parse(reply) == {"verdict": "findings", "findings": [{"title": "exponent", "action": "fix"}]}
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
                     "reply_chars": 0, "output_tokens": 32000, "reasoning_tokens": 32000, "failure": "empty_reply"}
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
    assert review.parse('{"verdict": "ok"}') == {"verdict": "ok", "findings": []}
    assert review.parse('{"findings": []}') == {"verdict": "ok", "findings": []}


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
