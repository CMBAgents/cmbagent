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
import sys
from typing import List, Literal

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
    """The workflow for this task: the caller's when `ctx.workflow` names one, else the router model's; `staged` when
    the call fails."""
    fixed = getattr(ctx, "workflow", "auto")
    if fixed in WORKFLOWS:
        return WorkflowChoice(workflow=fixed, reasons=["set by the caller (PlanContext.workflow)"])
    from cmbagent_lg.llms import chat_model, invoke_with_transient_retry, model_failure_types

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
    except (model_failure_types() + (ValueError, TypeError)) as e:
        return WorkflowChoice(workflow="staged", reasons=[
            f"the router call failed ({type(e).__name__}: {' '.join(str(e).split())[:160]}); staged is the fallback"])
    return choice


def single_plan(choice: WorkflowChoice) -> Plan:
    """The one-step plan of the `single` workflow."""
    step = Step(sub_task=WORKFLOW_YAML["single_step"].strip(), sub_task_agent="engineer",
                bullet_points=list(WORKFLOW_YAML["single_bullets"]))
    return Plan(sub_tasks=[step], workflow="single", workflow_reasons=list(choice.reasons))


# ── planning-graph nodes ─────────────────────────────────────────────────


def route_workflow(state, runtime):
    """First node of the planning graph: choose the workflow; for `single`, the plan is ready."""
    ctx = runtime.context
    choice = choose_workflow(ctx)
    print(f"[workflow] {choice.workflow}: " + " | ".join(choice.reasons), file=sys.stderr, flush=True)
    out = {"workflow": choice.workflow, "workflow_reasons": list(choice.reasons)}
    if choice.workflow == "single":
        out["current_plan"] = single_plan(choice)
    return out


def route_after_workflow(state, runtime) -> str:
    return "end" if state.get("workflow") == "single" else "planner"


def tag_plan(plan: Plan, state) -> Plan:
    """The plan with the router's choice attached (no change when the router did not run)."""
    wf = state.get("workflow")
    if not wf:
        return plan
    return plan.model_copy(update={"workflow": wf, "workflow_reasons": list(state.get("workflow_reasons") or [])})
