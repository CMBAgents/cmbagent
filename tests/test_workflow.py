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
    (tmp_path / "codebase").mkdir()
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
    assert out == {"review_rounds_done": 2}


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
