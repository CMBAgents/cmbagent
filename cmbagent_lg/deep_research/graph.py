"""Compiled deep_research graph — one Plan in, executed step-by-step out.

    START → run_step → independent_review → adaptive_review ─(route_after_review)─► replan_tail
                            │ no / disabled                          │
                            ├──────────► run_step (next step)        ▼
                            └──────────► END                     format_tail
                                              ▲                       │
                                              │                       ▼
                                       (route_after_merge) ◄──── merge_plan

With the workflow layer on, a step that ran out of budget goes from `adaptive_review` to `redo_step`, which revises
that step and runs it again (`deep_research/exhaustion.py`), or the run ends (halted, or `needs_resources`).

With a workflow deadline (`PlanContext.workflow_deadline`), a step, redo or replan that cannot start in the time
left, or a step the deadline cut short, goes to `deadline_stop`, which records the stop (`workflow/deadline.py`).

`run_step` invokes `self_debug_graph` / `researcher_graph` once per `Step`,
threading an accumulated `previous_steps_execution_summary` through so each step
sees prior steps' code/output and the workspace file manifest. `adaptive_review`
reviews the just-finished step and, when warranted, rewrites the not-yet-run tail
(completed steps stay frozen); with `PlanContext.adaptive_planning` False it
early-returns with no LLM call and `route_after_review` reduces to `after_step`.

An invoke first settles, in its first `run_step`, what an earlier pass's independent review left in the run directory
(`workflow/review.py`, `at_start`): the fix steps, records and copies of reviews made after steps that run again are
set aside, and an invoke that starts from seeded outcomes (a caller resuming a run) makes the review that was due and
left no record and puts back a fix step the run was stopped in.

`build_deep_research_graph()` looks node functions up on the `nodes` module at
build time (not import-bound), so a caller can monkeypatch them before building —
which the tests rely on. The module-level `graph` is the compiled default.
"""

from langgraph.graph import StateGraph, START, END

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research.state import DeepResearchState


def build_deep_research_graph():
    """Compile and return the deep_research graph (adaptive by default)."""
    from cmbagent_lg.deep_research import nodes
    from cmbagent_lg.workflow import review

    return (
        StateGraph(DeepResearchState, context_schema=PlanContext)
        .add_node("run_step", nodes.run_step)
        .add_node("independent_review", review.independent_review)
        .add_node("adaptive_review", nodes.adaptive_review)
        .add_node("replan_tail", nodes.replan_tail)
        .add_node("format_tail", nodes.format_tail)
        .add_node("merge_plan", nodes.merge_plan)
        .add_node("redo_step", nodes.redo_step)
        .add_node("deadline_stop", nodes.deadline_stop)
        .add_edge(START, "run_step")
        .add_edge("run_step", "independent_review")
        .add_edge("independent_review", "adaptive_review")
        .add_conditional_edges(
            "adaptive_review",
            nodes.route_after_review,
            {"replan_tail": "replan_tail", "run_step": "run_step", "redo_step": "redo_step",
             "deadline_stop": "deadline_stop", END: END},
        )
        .add_conditional_edges("redo_step", nodes.route_after_redo,
                               {"run_step": "run_step", "deadline_stop": "deadline_stop"})
        .add_edge("deadline_stop", END)
        .add_edge("replan_tail", "format_tail")
        .add_edge("format_tail", "merge_plan")
        .add_conditional_edges(
            "merge_plan",
            nodes.route_after_merge,
            {"run_step": "run_step", "deadline_stop": "deadline_stop", END: END},
        )
        .compile()
    )


graph = build_deep_research_graph()
