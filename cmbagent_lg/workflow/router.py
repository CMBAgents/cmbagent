"""The workflow router: one node at the start of the planning graph that reads the task and chooses how it is run.

- `single`: the whole task as ONE loop-engineer step (no planner); every deliverable comes out of one working session.
- `staged`: the planner's steps, with each step's loop starting from the previous steps' accounts.
- `open`: staged, with longer loop budgets (`budgets.py`), for open-ended analyses written up by a final report step.

`PlanContext.workflow` fixes the choice ("single" / "staged" / "open"); "auto" (the default) asks the router's model,
with `workflow_hint` from the caller in its prompt. A router call that fails falls back to `staged`, the behaviour
before the router existed. The choice and its reasons travel with the plan (`Plan.workflow`,
`Plan.workflow_reasons`); `deep_research` writes them to `logs/workflow.json`.
"""

from __future__ import annotations

import os
import re
import sys
import time
from typing import List, Literal, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.prompt_utils import SafeDict, load_yaml

WORKFLOW_YAML = load_yaml("cmbagent_lg.workflow.templates", "workflow.yaml")
WORKFLOWS = ("single", "staged", "open")
_MAX_INPUT_ENTRIES = 60


class WorkflowChoice(BaseModel):
    """The router's answer."""

    workflow: Literal["single", "staged", "open"] = Field(description="The workflow to run.")
    reasons: List[str] = Field(description="Two to four short reasons, each naming the feature of the task that "
                                           "decided the choice.")


def input_listing(ctx: PlanContext, limit: int = _MAX_INPUT_ENTRIES) -> str:
    """The top level of each input root (`PlanContext.input_roots`): names and sizes, at most `limit` entries."""
    lines: list = []
    for root in getattr(ctx, "input_roots", None) or []:
        root = os.path.expanduser(str(root))
        try:
            names = sorted(os.listdir(root))
        except OSError:
            lines.append(f"{root}: (not readable)")
            continue
        lines.append(f"{root}: {len(names)} entries")
        for name in names[:limit - len(lines)]:
            p = os.path.join(root, name)
            kind = "dir" if os.path.isdir(p) else f"{os.path.getsize(p)} bytes" if os.path.isfile(p) else "?"
            lines.append(f"  {name} ({kind})")
        if len(lines) >= limit:
            lines.append("  ...")
            break
    return "\n".join(lines) or "(none listed)"


def router_prompt(ctx: PlanContext) -> str:
    agents = "\n".join(f"- {n}: {d}" for n, d in (ctx.available_agents or [])) or "(not stated)"
    return WORKFLOW_YAML["router"].format_map(SafeDict(
        main_task=ctx.main_task, caller_instructions=(ctx.planner_append_instructions or "").strip() or "(none)",
        agents=agents, inputs=input_listing(ctx), hint=(getattr(ctx, "workflow_hint", "") or "").strip() or "(none)"))


def choose_workflow(ctx: PlanContext) -> WorkflowChoice:
    """The workflow for this task: the caller's when `ctx.workflow` names one; `staged` when the layer is on only
    through the loop engineer (`workflow="off"`); else the router model's, and `staged` when that call fails for any
    reason."""
    fixed = getattr(ctx, "workflow", "off")
    if fixed in WORKFLOWS:
        return WorkflowChoice(workflow=fixed, reasons=["set by the caller (PlanContext.workflow)"])
    if fixed == "off":
        return WorkflowChoice(workflow="staged", reasons=["the loop engineer without a workflow: staged, no router call"])
    from cmbagent_lg.llms import chat_model, invoke_with_transient_retry

    model = getattr(ctx, "workflow_model", None) or ctx.planner_model
    try:
        structured = chat_model(model, "critic").with_structured_output(WorkflowChoice)
        choice = invoke_with_transient_retry(
            lambda: structured.invoke([SystemMessage(router_prompt(ctx)),
                                       HumanMessage("Choose the workflow and give your reasons.")],
                                      config={"tags": ["workflow_router"]}),
            label="workflow router")
        if not isinstance(choice, WorkflowChoice):
            choice = WorkflowChoice.model_validate(choice)
    except Exception as e:  # noqa: BLE001 - a rate limit, a lost connection or an unusable answer: the planner runs
        return WorkflowChoice(workflow="staged", reasons=[
            f"the router call failed ({type(e).__name__}: {' '.join(str(e).split())[:160]}); staged is the fallback"])
    return choice


_REPORT_WORDS = re.compile(r"\b(report|write-?up|results? section|section of (the|a) paper)\b", re.I)


def caller_wants_report(ctx: PlanContext) -> bool:
    """True when a report-writing agent is available and the caller's planner instructions ask for a written report
    (a final results section, a write-up): the run must then end with that agent's report, not with the engineer's
    code and output."""
    names = {n for n, _ in (ctx.available_agents or [])}
    return "researcher" in names and bool(_REPORT_WORDS.search(ctx.planner_append_instructions or ""))


def single_plan(choice: WorkflowChoice, ctx: Optional[PlanContext] = None) -> Plan:
    """The plan of the `single` workflow: one engineer step for the whole computation, followed by the report step
    when the caller asks for a written report (`caller_wants_report`)."""
    steps = [Step(sub_task=WORKFLOW_YAML["single_step"].strip(), sub_task_agent="engineer",
                  bullet_points=list(WORKFLOW_YAML["single_bullets"]))]
    if ctx is not None and caller_wants_report(ctx):
        steps.append(Step(sub_task=WORKFLOW_YAML["single_report_step"].strip(), sub_task_agent="researcher",
                          bullet_points=list(WORKFLOW_YAML["single_report_bullets"])))
    return Plan(sub_tasks=steps, workflow="single", workflow_reasons=list(choice.reasons))


# ── planning-graph nodes ─────────────────────────────────────────────────


def route_workflow(state, runtime):
    """First node of the planning graph: choose the workflow; for `single`, the plan is ready. Nothing at all
    (no model call, no state) when the workflow layer is off."""
    from cmbagent_lg.workflow import layer_on

    ctx = runtime.context
    if not layer_on(ctx):
        return {}
    t0 = time.perf_counter()
    choice = choose_workflow(ctx)
    from cmbagent_lg.workflow import run_timing

    run_timing.add(ctx, None, "router", time.perf_counter() - t0)
    print(f"[workflow] {choice.workflow}: " + " | ".join(choice.reasons), file=sys.stderr, flush=True)
    out = {"workflow": choice.workflow, "workflow_reasons": list(choice.reasons)}
    if choice.workflow == "single":
        out["current_plan"] = single_plan(choice, ctx)
    return out


def route_after_workflow(state, runtime) -> str:
    return "end" if state.get("workflow") == "single" else "planner"


def tag_plan(plan: Plan, state) -> Plan:
    """The plan with the router's choice attached (no change when the router did not run)."""
    wf = state.get("workflow")
    if not wf:
        return plan
    return plan.model_copy(update={"workflow": wf, "workflow_reasons": list(state.get("workflow_reasons") or [])})
