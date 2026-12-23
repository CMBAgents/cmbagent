"""A researcher step asked to save its report to a file.

The researcher's tools only read, and the engine saves its report. A plan whose researcher step
says "save the section under `data/...`" used to end the run on that step: the evaluator found
the report complete, saw no such file, and failed every attempt.

  (a) the researcher's step evaluator, and the researcher, are told the fact; the engineer's
      evaluator is not; the text holds no step number before the per-step part of the prompt;
  (b) the planner, the plan reviewer and the replanners are given a rule against such steps;
  (c) the verdict is the evaluator's: no code passes a report that its evaluator failed, for a
      missing file or for content; the step runs as planned, and one that needs code goes to the
      engineer.

    PYTHONPATH=. python -m pytest tests/test_report_delivery.py
"""
import types

import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import END

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr_nodes
from cmbagent_lg.deep_research.prompts import adaptive_replanner_user
from cmbagent_lg.deep_research.schemas import AdaptiveReview
from cmbagent_lg.planning import nodes as plan_nodes
from cmbagent_lg.planning import prompts as p_prompts
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.prompt_utils import schema_field_brief
from cmbagent_lg.researcher import nodes as r_nodes
from cmbagent_lg.researcher import prompts as r_prompts
from cmbagent_lg.researcher import react_researcher as r_react
from cmbagent_lg.researcher.graph import graph as researcher_graph
from cmbagent_lg.self_debug import prompts as e_prompts
from cmbagent_lg.self_debug.schemas import EngineerResponse, StepVerdict


def _rt(ctx):
    return types.SimpleNamespace(context=ctx)


def _ctx(**kw):
    return PlanContext(main_task=kw.pop("main_task", "t"), **kw)


ENG = Step(sub_task="Fit the model and tabulate the residuals", sub_task_agent="engineer",
           bullet_points=["Save the fit table and the residual figure flat under `data/`.",
                          "Write the summary to `data/summary.json`."])
CONTENT = ["Report every fitted value with its uncertainty, quoting the table of step 1.",
           "State which checks passed and which are inconclusive."]
# A final report step that also asks for its report in a file.
NAMED = Step(
    sub_task="Write the report on the fit from the outputs of step 1.",
    sub_task_agent="researcher",
    bullet_points=["Store the finished report flat under `data/final_report.md`.", *CONTENT])
PLAIN = Step(sub_task="Write the final report", sub_task_agent="researcher", bullet_points=list(CONTENT))


def _researcher_step(*bullets, sub_task="Write the final report from the outputs of step 1"):
    return Step(sub_task=sub_task, sub_task_agent="researcher", bullet_points=list(bullets))


# ── (a) what the evaluators and the researcher are told ───────────────────────


def test_the_researcher_evaluator_is_told_the_fact_and_the_engineer_evaluator_is_not():
    ctx = _ctx()
    told = r_prompts.step_evaluator_instructions(ctx, PLAIN, "the report", [], step_number=3)
    flat = " ".join(told.split())
    assert "it cannot write, save, export, copy or rename a file" in flat
    assert "(The harness saves this step's report at `reports/step_3.md`.)" in flat
    assert "is MET by the report itself" in flat
    # ... and that the content requirements stand
    assert "Nothing changes for CONTENT" in flat and "has not fulfilled the step" in flat
    assert "{report" not in told
    for grounded in (False, True):          # both grounding policies carry it
        assert "HOW THIS STEP DELIVERS" in r_prompts.step_evaluator_instructions(
            ctx, PLAIN, "r", [], grounded=grounded, step_number=3)
    engineer = e_prompts.step_evaluator_instructions(ctx, ENG, "stdout", [], [])
    assert "HOW THIS STEP DELIVERS" not in engineer and "harness saves" not in engineer
    assert "MET by the report" not in engineer


def test_the_fact_is_about_the_report_only_and_not_about_a_file_the_report_cannot_be():
    told = " ".join(r_prompts.step_evaluator_instructions(_ctx(), PLAIN, "r", [], step_number=3).split())
    assert "to save, write, store or export the report, or text the report contains" in told
    assert ("A requirement for a file the report cannot be (a figure, a table of data, an output of code) is "
            "judged as written") in told
    assert "any other file" not in told and "in any format" not in told
    researcher = " ".join(r_prompts.researcher_instructions(_ctx(), PLAIN, "", step_number=5).split())
    assert "asks to save, write or export the report, or text the report contains, to a file" in researcher
    assert "something to a file" not in researcher


def test_the_researcher_is_told_the_same_fact():
    told = " ".join(r_prompts.researcher_instructions(_ctx(), PLAIN, "", step_number=5).split())
    assert "the harness saves it as this step's report" in told
    assert "(The harness saves this step's report at `reports/step_5.md`.)" in told
    assert "You have no tool that writes a file" in told
    assert r_prompts.report_relpath(5) == "reports/step_5.md"


def test_the_step_number_is_in_the_per_step_part_of_both_prompts_only():
    """The text before the sub-task is the same for every step of a run: the fact is stated
    without the step number, and the report's path is given next to the sub-task."""
    ctx = _ctx(evaluator_append_instructions="CALLER TEXT FOR THE EVALUATOR",
               researcher_append_instructions="CALLER TEXT FOR THE RESEARCHER")
    for build, caller in (
            (lambda n: r_prompts.step_evaluator_instructions(ctx, PLAIN, "r", [], step_number=n),
             "CALLER TEXT FOR THE EVALUATOR"),
            (lambda n: r_prompts.researcher_instructions(ctx, PLAIN, "", step_number=n),
             "CALLER TEXT FOR THE RESEARCHER")):
        third, eighth = build(3), build(8)
        assert third.count("step_3.md") == 1 and third.replace("step_3.md", "step_8.md") == eighth
        assert third.index("step_3.md") > third.index(caller)
        assert third.index("step_3.md") > third.index("CURRENT SUB-TASK")


def test_the_evaluator_node_names_the_report_of_its_step_and_asks_for_the_step_verdict(monkeypatch, tmp_path):
    seen = {}

    class _S:
        def invoke(self, msgs, **k):
            seen["system"], seen["user"] = msgs[0].content, msgs[1].content
            return StepVerdict(fulfilled=True)

    class _C:
        def with_structured_output(self, schema, *a, **k):
            seen["schema"] = schema
            return _S()
    monkeypatch.setattr(r_nodes, "_critic", lambda ctx: _C())
    r_nodes.step_evaluator({"step": PLAIN, "step_number": 7, "work_dir": str(tmp_path), "attempts": 1,
                            "current_report": "r"}, _rt(_ctx()))
    assert "`reports/step_7.md`" in seen["system"]
    assert seen["schema"] is StepVerdict and seen["user"].endswith(schema_field_brief(StepVerdict))


class _Formatter:
    """The formatter fake of `test_researcher_code_steps`: returns the given steps as the dynamic plan."""

    def __init__(self, steps):
        self.steps = steps

    def with_structured_output(self, *a, **k):
        return self

    def invoke(self, *a, **k):
        return plan_nodes._build_dynamic_plan_model(_ctx().available_agents)(
            sub_tasks=[s.model_dump(exclude={"reassigned_from", "kind", "redo_of"}) for s in self.steps])


@pytest.mark.parametrize("writer", ["researcher", "react_researcher"])
def test_both_report_writers_name_the_report_of_their_step(monkeypatch, tmp_path, writer):
    seen = []

    class _Records:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages, config=None):
            seen.append(messages[0].content)
            return AIMessage(content="# Report")
    module = r_nodes if writer == "researcher" else r_react
    monkeypatch.setattr(module, "_proposer", lambda ctx: _Records())
    getattr(module, writer)({"step": PLAIN, "step_number": 7, "work_dir": str(tmp_path), "attempts": 0},
                            _rt(_ctx(vlm_enabled=False)))
    assert len(seen) == 1 and seen[0].count("`reports/step_7.md`") == 1


# ── (b) what the planners are told ──────────────────────────────────────────


class _Model:
    def __init__(self, seen):
        self.seen = seen

    def invoke(self, msgs, config=None):
        self.seen.append(msgs[0].content)
        return types.SimpleNamespace(text="prose", content="prose")


def test_the_planner_and_the_reviewer_are_given_the_rule(monkeypatch):
    seen = []
    monkeypatch.setattr(plan_nodes, "_proposer", lambda ctx: _Model(seen))
    monkeypatch.setattr(plan_nodes, "_critic", lambda ctx: _Model(seen))
    plan_nodes.planner({}, _rt(_ctx()))
    plan_nodes.plan_reviewer({"current_plan": Plan(sub_tasks=[ENG, PLAIN]), "round": 1}, _rt(_ctx()))
    assert len(seen) == 2 and all(p_prompts.RESEARCHER_FILES_RULE in s for s in seen)
    # a team without a researcher is told nothing about one
    seen.clear()
    plan_nodes.planner({}, _rt(_ctx(available_agents=[("engineer", "Writes and runs code.")])))
    assert p_prompts.RESEARCHER_FILES_RULE not in seen[0] and "esearcher" not in seen[0].split("AVAILABLE AGENTS")[1]


def test_the_tail_replanner_is_given_the_rule(monkeypatch):
    seen = []
    monkeypatch.setattr(dr_nodes, "chat_model", lambda *a, **k: _Model(seen))
    ctx = _ctx(maximum_number_of_steps_in_plan=4, planner_append_instructions="CALLER TEXT FOR THE PLANNER")
    state = {"plan": Plan(sub_tasks=[ENG, PLAIN]), "step_index": 2,
             "adaptive_review": AdaptiveReview(needs_adaptation=True, recommendations=["r"]),
             "step_summaries": ["a"], "step_outcomes": [{"fulfilled": True}]}
    assert dr_nodes.replan_tail(state, _rt(ctx))["raw_tail"] == "prose"
    assert seen[0].endswith(p_prompts.RESEARCHER_FILES_RULE)
    # the caller's planner instructions do not reach the replanner: the rule cannot depend on them
    assert "CALLER TEXT FOR THE PLANNER" not in seen[0]
    assert "it is asked for no file" in " ".join(adaptive_replanner_user("c", "r", ["x"], step_budget=(4, 2)).split())


def test_the_redo_replanner_is_given_the_rule(monkeypatch, tmp_path):
    """`redo_step` writes replacement steps, a researcher step among them or not."""
    seen = []
    monkeypatch.setattr(dr_nodes, "chat_model", lambda *a, **k: _Model(seen))
    monkeypatch.setattr(dr_nodes, "_formatter", lambda ctx: _Formatter([ENG]))
    state = {"plan": Plan(sub_tasks=[ENG, PLAIN]), "step_index": 2, "work_dir": str(tmp_path),
             "step_summaries": ["a"], "step_outcomes": [{"step_number": 1, "fulfilled": False, "reason": "budget"}]}
    out = dr_nodes.redo_step(state, _rt(_ctx(workflow="staged")))
    assert len(seen) == 1 and seen[0].endswith(p_prompts.RESEARCHER_FILES_RULE)
    assert out["plan"].sub_tasks[0].redo_of["goal"] == ENG.sub_task
    # a team without a researcher is told nothing about one
    seen.clear()
    dr_nodes.redo_step(state, _rt(_ctx(workflow="staged", available_agents=[("engineer", "Writes and runs code.")])))
    assert len(seen) == 1 and p_prompts.RESEARCHER_FILES_RULE not in seen[0]


# ── (c) the verdict is the evaluator's ──────────────────────────────────────

FILE_MISSING = "The report was not saved to `data/final_report.md`: there is no such file."
# The report lacks something, said plainly or through a file.
CONTENT_MISSING = [
    "The report does not state the uncertainty of the slope.",
    "The limitations paragraph was not written to the file.",
    "The report omits the comparison of the two fits and was not saved to `data/summary.md`.",
    "`data/fig1.png` is missing from the report.",
    "No source files are cited for the quoted numbers.",
]


def _miss(unmet, feedback="see the unmet requirements"):
    return StepVerdict(fulfilled=False, unmet_requirements=list(unmet), feedback=feedback)


class _Critic:
    """The critic fake of `test_researcher_code_steps`: answers each call with the next verdict."""

    def __init__(self, verdicts):
        self.verdicts, self.calls = list(verdicts), 0

    def with_structured_output(self, *a, **k):
        return self

    def invoke(self, *a, **k):
        v = self.verdicts[min(self.calls, len(self.verdicts) - 1)]
        self.calls += 1
        return v.model_copy(deep=True)


def _evaluate(monkeypatch, tmp_path, verdict, step=NAMED, **state):
    monkeypatch.setattr(r_nodes, "_critic", lambda ctx: _Critic([verdict]))
    reports = tmp_path / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "step_2.md").write_text("the report")
    return r_nodes.step_evaluator({"step": step, "step_number": 2, "work_dir": str(tmp_path), "attempts": 1,
                                   "current_report": "the report", **state}, _rt(_ctx()))


@pytest.mark.parametrize("unmet", [[c] for c in CONTENT_MISSING] + [[FILE_MISSING], [FILE_MISSING, CONTENT_MISSING[0]]])
def test_a_report_its_evaluator_failed_is_a_failed_attempt(monkeypatch, tmp_path, unmet):
    """Whatever the items say: the prompt tells the evaluator about the file, and no code reads its verdict for it."""
    out = _evaluate(monkeypatch, tmp_path, _miss(unmet, feedback="state the uncertainty"))
    verdict = out["current_step_verdict"]
    assert verdict.fulfilled is False and verdict.unmet_requirements == list(unmet)      # every item stands
    assert len(out["step_feedback_history"]) == 1 and "state the uncertainty" in out["step_feedback_history"][0]
    assert not (tmp_path / "reports" / "step_2.md").exists()
    assert (tmp_path / "reports" / "step_2_failure_1.md").exists()                    # demoted, as before
    ctx = _ctx(max_n_attempts=3)
    assert r_nodes.route_after_step_evaluator({**out, "attempts": 1}, _rt(ctx)) == r_nodes.writer_node_name(ctx)
    assert r_nodes.route_after_step_evaluator({**out, "attempts": 3}, _rt(ctx)) == END


class _Writer:
    def __init__(self, text="# Report\n\nThe slope is reported in the table of step 1."):
        self.text = text

    def invoke(self, *a, **k):
        return types.SimpleNamespace(content=self.text)


def _graph_ctx(**kw):
    return _ctx(max_n_attempts=3, researcher_mode="plain", claim_audit_enabled=False, grounding_enabled=False,
                vlm_enabled=False, **kw)


def _fakes(monkeypatch, verdict, writer=None):
    critic = _Critic([verdict])
    monkeypatch.setattr(r_nodes, "_proposer", lambda ctx: writer or _Writer())
    monkeypatch.setattr(r_nodes, "_critic", lambda ctx: critic)
    return critic


def _run_researcher(monkeypatch, tmp_path, verdict, step):
    critic = _fakes(monkeypatch, verdict)
    out = researcher_graph.invoke({"step": step, "step_number": 2, "work_dir": str(tmp_path)}, context=_graph_ctx())
    return out, critic


@pytest.mark.parametrize("unmet", CONTENT_MISSING)
def test_an_evaluator_that_asks_for_content_spends_the_attempts_and_the_step_fails(monkeypatch, tmp_path, unmet):
    step = _researcher_step("State the slope with its uncertainty.", "Write a paragraph on the limitations of the fit.",
                            "Show the residual figure `data/fig1.png` and cite a source file for every number.")
    out, critic = _run_researcher(monkeypatch, tmp_path, _miss([unmet], feedback="add what is missing"), step)
    assert out["current_step_verdict"].fulfilled is False
    assert out["current_step_verdict"].unmet_requirements == [unmet]
    assert out["attempts"] == 3 and critic.calls == 3 and len(out["step_feedback_history"]) == 3
    assert not (tmp_path / "reports" / "step_2.md").exists()


# ── a file the report cannot be: the engineer's channel and the halt are those of before ─────


def _engineer(monkeypatch, n=1):
    seen = {}

    def invoke(inp, **k):
        seen["step"] = inp["step"]
        return {"current_step_verdict": StepVerdict(fulfilled=True), "attempts": 1, "step_number": n,
                "step": inp["step"], "current_code": EngineerResponse(python_code="print(1)", code_explanation="x"),
                "execution_stdout": "1\n"}
    monkeypatch.setattr(dr_nodes.self_debug_graph, "invoke", invoke, raising=False)
    return seen


def _format(monkeypatch, steps, ctx):
    monkeypatch.setattr(plan_nodes, "_formatter", lambda c: _Formatter(steps))
    return plan_nodes.format_plan({"raw_plan": "x", "round": 1}, _rt(ctx))["current_plan"]


def _run(plan, n, tmp_path, ctx):
    state = {"plan": plan, "step_index": n, "work_dir": str(tmp_path), "resume_settled": True,
             "step_outcomes": [{"step_number": i + 1, "fulfilled": True} for i in range(n - 1)],
             "step_summaries": [f"### Step {i + 1}" for i in range(n - 1)]}
    return dr_nodes.run_step(state, _rt(ctx))


def test_a_single_step_plan_asked_for_a_data_file_still_goes_to_the_engineer(monkeypatch, tmp_path):
    """The real researcher graph: the evaluator says the step requires writing the output file. The
    engineer runs the step as planned."""
    only = _researcher_step("One row per fitted value, with its uncertainty.",
                            sub_task="Extract the fitted values quoted in the notes and save the table to "
                                     "`data/fit_table.csv`.")
    ctx = _graph_ctx()
    plan = _format(monkeypatch, [only], ctx)
    assert plan.sub_tasks[0].sub_task == only.sub_task and plan.sub_tasks[0].bullet_points == only.bullet_points
    unmet = "`data/fit_table.csv` was not created."
    critic = _fakes(monkeypatch, _miss([unmet], feedback="The step requires writing the output file "
                                                         "`data/fit_table.csv`; the report alone does not."))
    seen = _engineer(monkeypatch)
    out = _run(plan, 1, tmp_path, ctx)
    assert seen["step"].sub_task == only.sub_task and seen["step"].sub_task_agent == "engineer"
    outcome = out["step_outcomes"][-1]
    assert outcome["fulfilled"] is True and outcome["reassigned"]["source"] == "verdict" and critic.calls == 1


def test_a_middle_step_whose_report_says_it_cannot_run_code_goes_to_the_engineer_as_planned(monkeypatch, tmp_path):
    """The verdict lists only the missing file; the engineer gets the step with its destination."""
    ctx = _graph_ctx()
    for k, (bullet, unmet) in enumerate([
            ("Produce the table of fitted values as `data/values.csv`.", "`data/values.csv` was not created."),
            ("Save the summary to `data/notes.md`.", "The summary was not saved to `data/notes.md`.")]):
        middle = _researcher_step(bullet, sub_task="Derive the table of fitted values.")
        plan = _format(monkeypatch, [middle, PLAIN], ctx)
        assert plan.sub_tasks[0].sub_task_agent == "researcher" and plan.sub_tasks[0].bullet_points == [bullet]
        _fakes(monkeypatch, _miss([unmet], feedback="No table was produced."),
               writer=_Writer("I cannot execute code to produce the table, so no values are given."))
        seen = _engineer(monkeypatch)
        out = _run(plan, 1, tmp_path / str(k), ctx)
        assert seen["step"].bullet_points == middle.bullet_points and seen["step"].sub_task_agent == "engineer"
        assert out["step_outcomes"][-1]["reassigned"]["source"] == "report"
        assert out["plan"].sub_tasks[0].bullet_points == middle.bullet_points


def test_the_final_report_step_runs_as_planned(monkeypatch, tmp_path):
    """No code edits the step: the evaluator reads the ask, and is told what meets it."""
    ctx = _graph_ctx()
    plan = _format(monkeypatch, [ENG, NAMED], ctx)
    assert plan.sub_tasks[1].bullet_points == NAMED.bullet_points
    seen = {}

    class _Reads(_Critic):
        def invoke(self, msgs, *a, **k):
            seen["system"] = msgs[0].content
            return super().invoke()
    monkeypatch.setattr(r_nodes, "_proposer", lambda ctx: _Writer())
    monkeypatch.setattr(r_nodes, "_critic", lambda ctx: _Reads([StepVerdict(fulfilled=True)]))
    out = _run(plan, 2, tmp_path, ctx)
    assert out["step_outcomes"][-1]["fulfilled"] is True and "plan" not in out
    assert NAMED.bullet_points[0] in seen["system"] and "is MET by the report itself" in seen["system"]
    assert (tmp_path / "reports" / "step_2.md").exists()


def test_a_final_step_asked_for_the_tasks_data_file_still_fails_without_it(monkeypatch, tmp_path):
    """The task's own deliverable is a data file and the last step is the researcher's: the
    step fails, as it did, and the run says so."""
    ctx = _graph_ctx(main_task="Fit the line. Write the answer as JSON to `answer.json`.")
    last = _researcher_step("Write the answer as JSON to `answer.json` with the keys `slope` and `intercept`.",
                            sub_task="Write the final answer.")
    plan = _format(monkeypatch, [ENG, last], ctx)
    assert plan.sub_tasks[1].bullet_points == last.bullet_points
    unmet = "`answer.json` was not created."
    critic = _fakes(monkeypatch, _miss([unmet], feedback="The answer file is missing."))
    out = _run(plan, 2, tmp_path, ctx)
    outcome = out["step_outcomes"][-1]
    assert outcome["fulfilled"] is False and outcome["attempts"] == 3 and critic.calls == 3
    assert "plan" not in out
