"""Prompt builders for the adaptive reviewer and the tail replanner.

Both reasoning models write free-form PROSE; a downstream formatter converts it
into the typed `AdaptiveReview` / `Plan` objects.
"""

from __future__ import annotations

from typing import List

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.prompts import numbers_rule


def adaptive_reviewer_instructions(ctx: PlanContext) -> str:
    return (
        "You are the adaptive plan reviewer in a step-by-step research system.\n"
        f"The overall task is:\n{ctx.main_task}\n\n"
        "A plan is being executed one step at a time. You are called right after "
        "a step finishes. Given a summary of what that step produced and the list "
        "of steps that have not yet run, decide whether the remaining steps should "
        "be rewritten so the plan still makes sense in light of the latest result.\n\n"
        "Adapt only when the new information genuinely changes what should happen "
        "next (e.g. a result invalidates a later step, or suggests a better one). "
        "If the remaining steps are still appropriate, do not adapt.\n\n"
        "NEVER recommend an adaptation whose PURPOSE is to discard, delete, clean "
        "up, or move artifacts that earlier steps already produced — those outputs "
        "are what the run must still be holding when it ends. (Recomputing or "
        "correcting an artifact in place is fine; removing it is not.) If an "
        "earlier step already produced what a later step was meant to produce, the "
        "remaining step is already SATISFIED: recommend dropping it (or reducing it "
        "to a read-only verification) — never recommend removing the outputs. A "
        "research run must END holding its results, not tidy them away.\n\n"
        "Preserve the separation of expensive work from its presentation: when the "
        "visualization, post-processing, or reporting of a result an earlier step "
        "already computed and saved should change, recommend rewriting that cheap "
        "presentation step to read the saved artifacts back from disk — do NOT "
        "recommend re-running the expensive computation that produced them, and do "
        "NOT recommend folding the presentation back into a compute step.\n\n"
        "Write your assessment in natural prose — a downstream specialist will "
        "extract the structured decision. State clearly whether the remaining "
        "steps need to be rewritten and, if so, give concrete recommendations for "
        "the remaining steps only."
    )


def adaptive_reviewer_user(last_summary: str, last_outcome: dict, remaining_fmt: str,
                           failure_block: str | None = None) -> str:
    """The reviewer's turn. `failure_block` is set only when the step being reviewed
    FAILED by exhausting its attempt budget, in which case the choice is a rewritten
    tail or a halted run; None renders the prompt exactly as before."""
    failure = f"----- WHY YOU ARE BEING CALLED -----\n{failure_block}\n\n" if failure_block else ""
    return (
        f"{failure}"
        "----- STEP JUST COMPLETED (summary) -----\n"
        f"{last_summary}\n\n"
        f"Outcome: {last_outcome}\n\n"
        "----- REMAINING STEPS (not yet executed) -----\n"
        f"{remaining_fmt}\n\n"
        "Decide whether the remaining steps need to be rewritten. Explain your "
        "decision, and if the tail should change give concrete recommendations "
        "for the remaining steps only."
    )


def _pack_block(ctx: PlanContext) -> str:
    """The data pack's index for a replanner (`datapack.prompt_block`), or "" when the run names no pack."""
    from cmbagent_lg.datapack import prompt_block

    block = prompt_block(ctx, "planner")
    return block + "\n" if block else ""


def adaptive_replanner_instructions(ctx: PlanContext) -> str:
    return (
        "You are the planner in an adaptive research system, rewriting the tail "
        "of a plan mid-execution.\n"
        f"The overall task is:\n{ctx.main_task}\n\n"
        "The already-completed steps are FIXED and must not be reproposed. Produce "
        "a new ordered list of steps to REPLACE the remaining (not-yet-executed) "
        "steps, incorporating the reviewer's recommendations. Keep the new tail "
        "focused and minimal — only what is still needed to finish the task.\n\n"
        "Two hard rules: (1) the replacement steps must PRESERVE every deliverable "
        "the completed steps produced — never propose a step whose purpose is to "
        "delete, remove, clean up, or move an earlier step's output files; those "
        "are the results the run must end holding (replacing a wrong artifact with "
        "a corrected one is allowed; discarding it is not). (2) If the remaining work is already "
        "done, return an EMPTY tail (no steps) — a plan that has produced its "
        "deliverables is COMPLETE, not in need of teardown or tidying. Never "
        "manufacture cleanup/verification-by-deletion work to fill the tail.\n\n"
        "Keep expensive work separate from its presentation: a step that "
        "visualizes, post-processes, or reports a result an earlier step already "
        "computed and saved must READ those saved artifacts from disk — never fold "
        "such presentation back into a step that re-runs the expensive computation, "
        "and never merge a heavy computation and its presentation into one step. If "
        "you add or rewrite a presentation/post-processing step, have it load the "
        "existing outputs rather than recompute them.\n\n"
        + numbers_rule(ctx, "{}\n\n") + _pack_block(ctx) +
        "Write the replacement tail in natural prose — a downstream specialist "
        "will extract the structured steps. For each step describe the sub-task, "
        "which agent runs it, and the bullet-point instructions."
    )


def step_budget_block(cap: int, slots: int) -> str:
    """What the replanner is told about the plan cap: the completed steps are frozen, so the
    tail has `slots` = cap − completed steps at most, and its last step must produce the
    task's final outputs."""
    if slots <= 0:
        return (f"The plan is capped at {cap} steps and all {cap} are used by completed steps, "
                "which are frozen: no step can be added. Return an EMPTY tail.")
    return (
        f"The plan is capped at {cap} steps. The completed steps are frozen and use "
        f"{cap - slots} of them, so the replacement tail may have AT MOST {slots} "
        f"step{'s' if slots != 1 else ''}. Plan within that number: merge work into fewer "
        "steps rather than propose more, because steps beyond the limit are cut. The LAST step "
        "of the tail must produce the task's final deliverables (the output files the task "
        "asks for), and every remaining step must be one the deliverables need. A step whose "
        "agent only writes a report delivers that report, which the harness saves: it is asked "
        "for no file."
    )


def adaptive_replanner_user(
    completed_fmt: str, remaining_fmt: str, recommendations: List[str],
    failure_block: str | None = None, step_budget: tuple | None = None,
) -> str:
    """The replanner's turn. `failure_block` is set only when the tail is being
    rewritten BECAUSE a step ran out of attempts (not because a result suggested a
    better next step); `step_budget` is `(cap, free slots)` when the plan has a step cap.
    None for both renders the prompt exactly as before."""
    recs = "\n".join(f"- {r}" for r in recommendations) or "(none)"
    failure = f"----- WHY THE TAIL IS BEING REWRITTEN -----\n{failure_block}\n\n" if failure_block else ""
    budget = (f"----- STEP BUDGET -----\n{step_budget_block(*step_budget)}\n\n"
              if step_budget is not None else "")
    return (
        f"{failure}"
        "----- COMPLETED STEPS (fixed — do not reproduce) -----\n"
        f"{completed_fmt}\n\n"
        "----- CURRENT REMAINING STEPS (to be replaced) -----\n"
        f"{remaining_fmt}\n\n"
        "----- REVIEWER RECOMMENDATIONS -----\n"
        f"{recs}\n\n"
        f"{budget}"
        "Now describe the replacement tail as an ordered list of steps."
    )


def step_redo_instructions(ctx: PlanContext) -> str:
    """The replanner's instructions when ONE step ran out of budget and is redone (`nodes.redo_step`): the same goal,
    in smaller steps or a simpler approach; the completed steps and the later steps stay as they are."""
    return (
        "You are the planner in a step-by-step research system. One step of the plan ran out of its budget before "
        "it delivered, and it will be run again. You revise THAT step only.\n"
        f"The overall task is:\n{ctx.main_task}\n\n"
        "Write the replacement for the failed step: one step, or a few smaller steps run one after another, that "
        "together reach exactly the same goal and deliver the same outputs (the same file names and quantities) "
        "for the later steps, which stay as they are and rely on them. Make each step smaller or its approach "
        "simpler than the failed one, using what the failed try established and the files it left: split a long "
        "computation into parts that each save their results, compute a smaller first version and then the rest, "
        "or reuse what earlier steps saved. Do not drop a requirement: if one must be reduced to fit, say so in "
        "the step's instructions, with what is delivered instead. The completed steps are fixed; never repeat their "
        "work and never delete, clean up or move their outputs.\n\n"
        + numbers_rule(ctx, "{}\n\n") + _pack_block(ctx) +
        "Write the replacement steps in natural prose — a downstream specialist will extract them. For each step "
        "give the sub-task, the agent that runs it, and the bullet-point instructions."
    )


def step_redo_user(completed_fmt: str, failed_fmt: str, later_fmt: str, brief: str, max_steps: int) -> str:
    """The replanner's turn for a redo: what was done, the failed step, why it failed, the later steps (kept),
    and how many steps the replacement may have."""
    return (
        "----- COMPLETED STEPS (fixed) -----\n"
        f"{completed_fmt}\n\n"
        "----- THE STEP THAT RAN OUT OF BUDGET (to be replaced) -----\n"
        f"{failed_fmt}\n\n"
        "----- WHAT HAPPENED -----\n"
        f"{brief}\n\n"
        "----- LATER STEPS (kept as they are; they rely on this step's outputs) -----\n"
        f"{later_fmt}\n\n"
        f"Write the replacement: at most {max_steps} step{'s' if max_steps != 1 else ''}, run in order, reaching "
        "the failed step's goal."
    )
