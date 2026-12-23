"""Deep-research orchestrator nodes: run one Step, then decide what's next.

`run_step` builds the cross-step context (prior summaries + a freshly-scanned
workspace file manifest) and invokes the sub-graph for the step's agent
(`engineer` → self_debug, `researcher` → researcher; anything else halts the
plan). `after_step` advances or halts based on the step's outcome.

Per-step state resets automatically — each step is a fresh sub-graph invoke —
so this state carries only the cross-step things.
"""

from __future__ import annotations

import os
import re
import sys
import json
from pathlib import Path
from typing import Optional

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END
from langgraph.runtime import Runtime

from cmbagent_lg.context import DEFAULT_AVAILABLE_AGENTS, PlanContext
from cmbagent_lg.deep_research.prompts import (
    adaptive_replanner_instructions,
    adaptive_replanner_user,
    adaptive_reviewer_instructions,
    adaptive_reviewer_user,
)
from cmbagent_lg.deep_research.deliverables import fit_tail, task_deliverables
from cmbagent_lg.deep_research.file_schema import schema_line
from cmbagent_lg.deep_research.schemas import AdaptiveReview
from cmbagent_lg.deep_research.state import DeepResearchState
from cmbagent_lg.llms import ModelCallFailed, chat_model
from cmbagent_lg.persistence import save_analysis_status, save_deep_research_summary
from cmbagent_lg.planning.nodes import _build_dynamic_plan_model, _formatter
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.researcher.graph import graph as researcher_graph
from cmbagent_lg.self_debug.attempt_budget import outcome_fields as grace_outcome_fields
from cmbagent_lg.self_debug.graph import graph as self_debug_graph
from cmbagent_lg.self_debug.prompts import NO_STDOUT_MARKER, _head_tail
from cmbagent_lg.self_debug.schemas import infeasible_substitutions
from cmbagent_lg.timing import timed_node


# Caps on one step's summary: these blocks are re-injected into every later
# step's prompt and into each checkpoint, so uncapped output is billed O(steps²).
_SUMMARY_STDOUT_HEAD, _SUMMARY_STDOUT_TAIL = 6000, 2000
_SUMMARY_CODE_HEAD, _SUMMARY_CODE_TAIL = 12000, 4000


def _checkpoint(work_dir, plan, outcomes, summaries, ctx=None, deadline=None) -> None:
    """Persist `logs/deep_research_run.json` + `logs/analysis_status.json` after every
    step (best-effort).

    Incremental writes leave a resumable checkpoint after a mid-run crash
    (next = last fulfilled step_number + 1). `analysis_status.json` is the
    machine-readable verdict on the run — `complete` only when every step is
    fulfilled — so a consumer (Denario's results stage) never has to infer it from
    the run summary or from the shape of a downstream file; the contract is in
    `cmbagent_lg.persistence`. A failed write must never break the run, so swallow
    errors, but write the status even when the summary write failed. With a data pack (`ctx.data_pack`) both
    files carry its name, version, content hash and the reads of its entries so far (`datapack.run_record`); after a
    stop at the workflow deadline both carry the stop's record (`deadline`, `workflow/deadline.py`).
    """
    if not work_dir:
        return
    pack = None
    if ctx is not None and getattr(ctx, "data_pack", None):
        from cmbagent_lg.datapack import run_record

        try:
            pack = run_record(ctx, outcomes)
        except Exception as e:  # noqa: BLE001 — the pack was validated at the start; a record is no cause to stop
            pack = {"path": str(ctx.data_pack), "error": f"{type(e).__name__}: {str(e)[:300]}"}
    try:
        if deadline:
            save_deep_research_summary(work_dir, plan, outcomes, summaries, data_pack=pack, deadline=deadline)
        else:
            save_deep_research_summary(work_dir, plan, outcomes, summaries, data_pack=pack)
    except Exception as e:  # noqa: BLE001 — checkpointing must not crash the run
        print(f"[deep_research] checkpoint write failed: {e}", file=sys.stderr, flush=True)
    try:
        wd_value = getattr(ctx, "workflow_deadline", None) if ctx is not None else None
        if deadline or wd_value is not None:
            save_analysis_status(work_dir, plan, outcomes, data_pack=pack, deadline=deadline,
                                 workflow_deadline=wd_value)
        else:
            save_analysis_status(work_dir, plan, outcomes, data_pack=pack)
    except Exception as e:  # noqa: BLE001
        print(f"[deep_research] analysis_status write failed: {e}", file=sys.stderr, flush=True)


# ── summary + manifest builders ─────────────────────────────────────────


def _build_step_summary(step: Step, sub_state: dict) -> str:
    """One per-step block appended to `step_summaries`: a
    `### Step N (agent): sub_task` header followed by the step's artifact
    (executed code + stdout for engineer, written report for researcher). The
    next step's agent sees this in its prompt.
    """
    n = sub_state.get("step_number", 1)
    lines = [f"### Step {n} ({step.sub_task_agent}): {step.sub_task}", ""]

    if step.sub_task_agent == "researcher":
        report = (sub_state.get("current_report") or "").strip()
        report_path = sub_state.get("report_path") or ""
        if report:
            # Full report, no truncation: downstream steps may need exact
            # wording (named methods, numbers, recommendations) to act on it.
            label = f"Written report ({report_path})" if report_path else "Written report"
            lines += [f"**{label}:**", "", report, ""]
        return "\n".join(lines)

    # engineer (and any future code-running agent)
    code_obj = sub_state.get("current_code")
    code = getattr(code_obj, "python_code", "") if code_obj else ""
    stdout = (sub_state.get("execution_stdout") or "").strip()
    if code:
        # Head+tail capped generously (16 kB): the next step's engineer needs
        # the exact I/O lines (e.g. `np.savez(..., train=...)` keys) to consume
        # what this step produced.
        lines += [
            "**Executed code:**",
            "```python",
            _head_tail(code, _SUMMARY_CODE_HEAD, _SUMMARY_CODE_TAIL),
            "```",
            "",
        ]
    # Rendered unconditionally: "this step printed nothing" is information —
    # otherwise a silent run is indistinguishable from an unrecorded one.
    lines += [
        "**Execution output:**",
        _head_tail(stdout, _SUMMARY_STDOUT_HEAD, _SUMMARY_STDOUT_TAIL) if stdout
        else NO_STDOUT_MARKER,
        "",
    ]
    # A requirement the step evaluator judged IMPOSSIBLE here completed the step
    # (`StepVerdict.infeasible_requirements`), so what was NOT delivered has to travel
    # with the step: a later step reading this block, and the reader of the final
    # report, would otherwise take a complete step to mean everything was delivered.
    verdict = sub_state.get("current_step_verdict")
    substituted = (
        infeasible_substitutions(verdict, step, sub_state)
        if step.sub_task_agent == "engineer" else []   # gated exactly as `run_step` is
    )
    if substituted:
        lines += ["**NOT DELIVERED — judged infeasible in this environment:**", ""]
        lines += [f"- {r}" for r in substituted]
        justification = getattr(verdict, "infeasible_justification", None)
        if justification:
            lines += ["", f"Why: {justification}"]
        # Greppable, and the thing a reader of the final report most needs: was the
        # impossibility CHECKED against the installed environment, or only asserted?
        audit = sub_state.get("infeasibility_check") or {}
        if audit.get("status") == "verified_absent":
            lines += ["", "Checked: " + (audit.get("detail") or "verified absent")]
        else:
            lines += ["", "UNVERIFIED infeasibility claim: the engine could not check "
                          "this against the installed environment or the data."]
        lines += [""]
    return "\n".join(lines)


# Entries in the listing's "other files" section (outputs outside the four engine
# sections: root files, work/, nested data/ ...); the rest are counted, not listed.
_WORKSPACE_OTHER_MAX = 60


def _build_workspace_manifest(work_dir: Optional[str]) -> str:
    """Flat listing of files under `codebase/`, `reports/`, `data/`, `logs/`, then every
    other file in the run directory (root files, `work/`, nested `data/` subdirectories),
    up to `_WORKSPACE_OTHER_MAX` of them.

    Everything generated so far, so an agent knows the exact relative paths to
    load earlier steps' work from; each data file also gets a one-line schema
    (columns, keys, arrays: `file_schema.py`), within a total budget. (Distinct from self_debug's
    `data_manifest`, which is provenance for *one* attempt's outputs.) The other-files
    section uses the same bounded walk as that manifest (`attempt_manifest`), so it
    skips the engine's directories, caches and symlinks, and says when it was cut.

    INVARIANT: must list every step's `codebase/step_N.log`. Once a step is
    compacted to a header (`_compact_summary`), that log is the only place its
    printed findings survive, and this listing is how the researcher finds it.
    The four sections are listed in full and come first; the budget applies only to
    the other-files section.
    """
    if not work_dir:
        return ""
    wd = Path(work_dir).expanduser()
    sections = [
        ("Python scripts (codebase/)",  wd / "codebase"),
        ("Research reports (reports/)", wd / "reports"),
        ("Data files (data/)",          wd / "data"),
        ("Run logs (logs/)",            wd / "logs"),
    ]
    rendered = []
    schema_budget = 8_000   # chars of schema lines in all; later files are listed by path only
    for label, sub in sections:
        if not sub.is_dir():
            continue
        files = sorted(p.relative_to(wd) for p in sub.iterdir() if p.is_file())
        if not files:
            continue
        rendered.append(f"**{label}:**")
        for p in files:
            rendered.append(f"- {p}")
            # data files carry their schema, so a later step loads the right columns and keys
            # instead of guessing them (file_schema.py)
            if sub.name == "data" and schema_budget > 0:
                line = schema_line(wd / p)
                if line:
                    rendered.append(f"    {line}")
                    schema_budget -= len(line)
        rendered.append("")
    try:
        from cmbagent_lg.self_debug.attempt_manifest import other_workspace_files

        others, truncated = other_workspace_files(wd)
    except Exception:  # noqa: BLE001 — the listing is a convenience, never a failure
        others, truncated = [], None
    if others or truncated:
        rendered.append("**Other files in the run directory:**")
        rendered.extend(f"- {rel}" for rel, _size in others[:_WORKSPACE_OTHER_MAX])
        if len(others) > _WORKSPACE_OTHER_MAX:
            rendered.append(f"- ... and {len(others) - _WORKSPACE_OTHER_MAX} more, not listed")
        if truncated:
            rendered.append(f"- (listing incomplete: {truncated})")
        rendered.append("")
    if not rendered:
        return ""
    return (
        "**WORKSPACE FILE MANIFEST** (use these exact paths to load earlier "
        "steps' artifacts):\n\n" + "\n".join(rendered)
    )


def _compact_summary(block: str) -> str:
    """Collapse one already-rendered step summary to its header + a pointer.

    For steps outside the recency window, keep the `### Step N (agent)` header
    and replace the body with a one-line pointer: the detail still lives on disk
    and can be re-opened via the WORKSPACE FILE MANIFEST paths. Turns the
    O(steps²) carryover bill into O(steps × recent_full)."""
    lines = block.splitlines()
    # Blocks always start with the `### Step …` header; fall back to the first
    # line if the shape ever changes.
    header = next((ln for ln in lines if ln.startswith("### Step")), lines[0] if lines else "")
    # Name the exact artifacts THIS agent wrote — an engineer step persists
    # `codebase/step_N.py` + `.log`, a researcher step `reports/step_N.md`. A
    # wrong path reads as authoritative and is worse than a vague pointer.
    m = re.match(r"### Step (\d+) \((\w+)\)", header)
    if m and m.group(2) == "researcher":
        n = m.group(1)
        pointer = (
            f"_(report body elided to bound context — re-open the full write-up "
            f"from `reports/step_{n}.md` if you need it.)_"
        )
    elif m:
        n = m.group(1)
        pointer = (
            f"_(code + full output elided to bound context — recover them if needed "
            f"from `codebase/step_{n}.py` (code) and `codebase/step_{n}.log` "
            f"(its complete stdout/stderr); any data files are under `data/`.)_"
        )
    else:
        pointer = (
            "_(code + output elided to bound context — re-open this step's "
            "artifacts from the WORKSPACE FILE MANIFEST below if you need them)_"
        )
    c = f"{header}\n{pointer}"
    # Never let the pointer make a block LARGER than the content it replaces.
    return c if len(c) < len(block) else block


def _bound_summaries(summaries: list, recent_full: Optional[int]) -> tuple[list, int]:
    """Compact all but the last `recent_full` summaries to one-line headers.
    Returns (rendered_summaries, n_condensed). `recent_full=None` (or >= len)
    keeps everything verbatim. Shared by `run_step` and `replan_tail` so both
    carryover paths bound identically."""
    if recent_full is None or recent_full >= len(summaries):
        return list(summaries), 0
    cut = len(summaries) - max(0, recent_full)
    older = [_compact_summary(s) for s in summaries[:cut]]
    n_condensed = sum(1 for s, o in zip(summaries[:cut], older) if o is not s)
    return older + list(summaries[cut:]), n_condensed


def _render_previous_steps(summaries: list, manifest: str,
                           recent_full: Optional[int] = None) -> str:
    """Combined block injected into the engineer/researcher prompt as
    `{previous_steps_execution_summary}`. Empty when both are empty so a
    standalone self_debug invocation isn't polluted with empty headers.

    `recent_full` bounds the carryover: only the last `recent_full` summaries are
    rendered VERBATIM, earlier ones collapse to a one-line header (see
    `_compact_summary`). `None` keeps every summary in full."""
    if not summaries and not manifest:
        return ""
    parts = []
    if summaries:
        parts.append("----- PREVIOUS STEPS -----")
        parts.append("")
        rendered, n_condensed = _bound_summaries(summaries, recent_full)
        if n_condensed:
            parts.append(
                f"_({n_condensed} earlier step(s) condensed to headers to bound "
                "context; their outputs remain on disk — see the manifest.)_")
            parts.append("")
        parts.extend(rendered)
    if manifest:
        if parts:
            parts.append("")
        parts.append(manifest)
    return "\n".join(parts).rstrip() + "\n"


_CODE_MARK = "**Executed code:**"
_OUTPUT_MARK = "**Execution output:**"
_NOT_DELIVERED_MARK = "**NOT DELIVERED"


def _without_code(block: str) -> str:
    """An engineer step's summary block with its executed code replaced by the script's path: the loop engineer
    works in the run directory and reads `codebase/step_K.py` when it needs it, so the code is not resent at every
    call of every later loop. Any other block is returned unchanged."""
    start = block.find(_CODE_MARK)
    end = block.rfind("\n" + _OUTPUT_MARK)
    m = re.match(r"### Step (\d+) \((\w+)\)", block)
    if start < 0 or end < start or not m:
        return block
    n = m.group(1)
    pointer = (f"**Script:** `codebase/step_{n}.py` (on disk; read it there when this step depends on its code; "
               f"its complete output is `codebase/step_{n}.log`).\n")
    return block[:start] + pointer + block[end + 1:]


def _render_previous_steps_for_loop(summaries: list, manifest: str) -> str:
    """`_render_previous_steps` for a step written by the loop engineer: no executed code (the scripts are on disk,
    their paths are given), the most recent step's summary in full, every earlier one condensed to its header and
    the paths of its files, keeping what it did not deliver. The loop's system prompt is resent at every call and
    the compaction trigger is what is left of `engineer_loop_compact_at_tokens` after it; a late step of a fleet run
    carried 75k characters of earlier steps' code and output there (68k tokens of prompt in all)."""
    if not summaries and not manifest:
        return ""
    parts = []
    if summaries:
        parts += ["----- PREVIOUS STEPS -----", ""]
        older = summaries[:-1]
        if older:
            parts += [f"_({len(older)} earlier step(s) condensed to headers; their scripts, outputs and reports are "
                      "on disk at the paths given and in the manifest.)_", ""]
        for block in older:
            short = _compact_summary(_without_code(block))
            k = block.find("\n" + _NOT_DELIVERED_MARK)
            if k >= 0 and _NOT_DELIVERED_MARK not in short:
                short = short.rstrip() + "\n" + block[k + 1:].rstrip()
            parts += [short, ""]
        parts.append(_without_code(summaries[-1]))
    if manifest:
        if parts:
            parts.append("")
        parts.append(manifest)
    return "\n".join(parts).rstrip() + "\n"


def _loop_step(ctx, step) -> bool:
    """The step is written by the loop engineer (`engineer_mode = "loop"` in the step's context, run locally)."""
    from cmbagent_lg.workflow import remote_execution

    return (getattr(step, "sub_task_agent", None) == "engineer" and getattr(ctx, "engineer_mode", "one_shot") == "loop"
            and not remote_execution())


# ── run_step node ───────────────────────────────────────────────────────


def evaluator_outcome_fields(sub_state: dict) -> dict:
    """The step outcome's record of how its verdicts were produced (self_debug/state.py), so a score can tell a
    model's verdict from an evaluator failure and a thinking-off retry from a first answer:

    - `step_evaluator_errors`: every step_evaluator model failure on the step;
    - `step_evaluator_failed_closed`: how many attempts failed closed (not only whether the last one did);
    - `execution_verdict_fallbacks`: execution verdicts decided from the return code and stderr;
    - `verdict_modes`: {"step": {mode: count}, "execution": {mode: count}}, present when a mode other than "model"
      (a provider without the structured retry) occurs, so Gemini outcomes are unchanged.

    Empty for an ordinary step on a provider without the retry."""
    out: dict = {}
    if sub_state.get("step_evaluator_errors_total"):
        out["step_evaluator_errors"] = sub_state["step_evaluator_errors_total"]
    step_modes = list(sub_state.get("step_verdict_modes") or [])
    exec_modes = list(sub_state.get("execution_verdict_modes") or [])
    n_closed = step_modes.count("failed_closed")
    if not step_modes and sub_state.get("step_evaluator_outcome") == "failed_closed":
        n_closed = 1                   # a state from before the modes were recorded
    if n_closed:
        out["step_evaluator_failed_closed"] = n_closed
    if sub_state.get("execution_verdict_fallbacks"):
        out["execution_verdict_fallbacks"] = sub_state["execution_verdict_fallbacks"]
    if any(m != "model" for m in step_modes + exec_modes):
        counts = {}
        for key, modes in (("step", step_modes), ("execution", exec_modes)):
            c: dict = {}
            for m in modes:
                c[m] = c.get(m, 0) + 1
            counts[key] = c
        out["verdict_modes"] = counts
    return out


@timed_node("run_step")
def run_step(
    state: DeepResearchState, runtime: Runtime[PlanContext]
) -> DeepResearchState:
    """Invoke self_debug for one Step; collect outcome + summary; advance index.

    The first step of an invoke first settles what an earlier pass's independent review left in the run directory
    (`workflow.review.at_start`): the fix steps, records and copies of reviews made after steps that now run again are
    set aside, and, in an invoke that starts from seeded outcomes (a resume), the review that was due and left no
    record is made and a fix step the run was stopped in is put back in the plan."""
    settled: dict = {}
    if not state.get("resume_settled"):
        settled = {"resume_settled": True}
        if state.get("work_dir"):
            from cmbagent_lg.workflow.review import at_start

            settled.update(at_start(state, runtime))
        halt = settled.pop("resume_halt", None)
        review_made = settled.pop("resume_review_made", False)
        state = {**state, **settled}
        if halt:
            # A fix step may have been stopped half way and could not be put back: no step starts on those outputs.
            n = state.get("step_index", 1)
            plan = state["plan"]
            step = plan.sub_tasks[n - 1] if 1 <= n <= len(plan.sub_tasks) else None
            return {**settled, **_not_started(state, runtime, plan, step, n, halt, "review_resume_failed")}
        if review_made and _deadline_gate(state, runtime, "run_step") != "run_step":
            # The review made at the resume took the time the next step needs, or found something the workflow
            # deadline leaves no time to fix: no step starts, and the run goes to `deadline_stop` as it does after
            # the review node, where this gate stands in a run that was not stopped.
            return settled
    return {**settled, **_run_step(state, runtime)}


def _run_step(state: DeepResearchState, runtime: Runtime[PlanContext]) -> DeepResearchState:
    plan = state["plan"]
    n = state.get("step_index", 1)
    # A restart index past the end of the plan used to surface as a bare
    # `IndexError: list index out of range` with no traceback reaching the operator.
    # Say which numbers disagree: the state is not one this plan's run can have left.
    if not 1 <= n <= len(plan.sub_tasks):
        given = len(state.get("step_outcomes") or [])
        raise ValueError(
            f"cannot start at step {n}: this plan has {len(plan.sub_tasks)} step(s), and {given} outcome(s) of "
            "completed steps were given with it. The restart point and the plan disagree: the step to start at was "
            "taken from another plan than the one passed here (a run record whose plan changed after the plan "
            "passed here was written, for example). No step was run."
        )
    step = plan.sub_tasks[n - 1]

    # Before the first step runs, leave an `in_progress` status on disk: a run that
    # crashes or is killed inside step 1 must not look like "no run" or "complete".
    # A step redone after it ran out of budget (`redo_step`) may leave no outcome behind it: that is not a fresh run.
    if not state.get("step_outcomes") and not state.get("redo_history"):
        _checkpoint(state.get("work_dir"), plan, [], [], ctx=_context(runtime))
        from cmbagent_lg.workflow import layer_on, review_on

        if layer_on(runtime.context):
            from cmbagent_lg.workflow import run_timing

            _set_aside_loop_logs(state.get("work_dir"))
            _write_workflow_record(state.get("work_dir"), plan, runtime.context)
            run_timing.claim(runtime.context, state.get("work_dir"))
        if n == 1 and state.get("work_dir") and review_on(runtime.context):
            # What the caller put in the run directory is an input: the review will not read it as delivered.
            from cmbagent_lg.workflow.review import record_files_before

            record_files_before(state.get("work_dir"))

    if _is_review_step(step) and state.get("work_dir"):
        # A review's fix step starts from the copy taken before it, whatever an earlier pass stopped inside the step
        # left behind; without that copy it does not start.
        stopped = _start_fix_step(state, runtime, plan, step, n)
        if stopped is not None:
            return stopped

    # Step banner — the interleaved [time]/[escalation] lines from the nested
    # sub-graph run otherwise blur step boundaries together.
    bar = "━" * 70
    print(
        f"\n{bar}\n▶ STEP {n}/{len(plan.sub_tasks)}: {step.sub_task}\n{bar}",
        file=sys.stderr,
        flush=True,
    )

    from cmbagent_lg.workflow.budgets import step_context

    if _loop_step(step_context(runtime.context, plan, step), step):
        summary_block = _render_previous_steps_for_loop(
            state.get("step_summaries", []), _build_workspace_manifest(state.get("work_dir")))
    else:
        summary_block = _render_previous_steps(
            state.get("step_summaries", []),
            _build_workspace_manifest(state.get("work_dir")),
            recent_full=getattr(runtime.context, "carryover_recent_full", None),
        )

    # Both sub-graphs return a StepVerdict-shaped `current_step_verdict`, so the
    # downstream outcome-building logic stays uniform.
    invoke_input = {
        "step": step,
        "work_dir": state.get("work_dir"),
        "step_number": n,
        "previous_steps_execution_summary": summary_block,
    }
    reassigned = None
    started = None
    deadline_out: dict = {}
    if getattr(runtime.context, "workflow_deadline", None) is not None:
        # The workflow deadline (`workflow/deadline.py`): when the run began, and a backup of the outputs the step may
        # change, so a step the deadline cuts short can be rolled back (a review's fix step has its own backup).
        from cmbagent_lg.workflow import deadline as _deadline

        started = _deadline.now()
        if not state.get("workflow_started_at"):
            deadline_out["workflow_started_at"] = started
        if state.get("work_dir"):
            _deadline.forget_clean_runs(state["work_dir"], n)      # a clean run of an earlier step under this number
        if state.get("work_dir") and not _is_review_step(step):
            from cmbagent_lg.workflow.review import backup_outputs

            res = backup_outputs(state["work_dir"], f"pre_step_{n}")
            if "skipped" in res:
                print(f"[deep_research] step {n}: no backup before it ({res['skipped']}); a cut at the deadline "
                      "cannot roll it back", file=sys.stderr, flush=True)
    try:
        sub_state, step, plan, reassigned = _run_sub_graph(state, runtime, plan, step, n, invoke_input)
    except ModelCallFailed as err:
        # A model call that ends the run (the researcher's, after its one retry) ends it as a failed step whose
        # reason says which call failed and why, so the status file and the caller read a reason, not a traceback.
        print(f"[deep_research] step {n}: {err}", file=sys.stderr, flush=True)
        outcome = {"step_number": n, "fulfilled": False, "reason": str(err), "model_failure": err.record()}
        new_summaries = state.get("step_summaries", []) + [
            f"### Step {n} ({step.sub_task_agent}): {step.sub_task}\n\n(not completed: {err})"]
        new_outcomes = state.get("step_outcomes", []) + [outcome]
        _checkpoint(state.get("work_dir"), plan, new_outcomes, new_summaries, ctx=_context(runtime))
        return {"step_summaries": new_summaries, "step_outcomes": new_outcomes, "step_index": n + 1}
    if sub_state is None:
        outcome = {
            "step_number": n,
            "fulfilled": False,
            "reason": (
                f"agent '{step.sub_task_agent}' not supported in v1 "
                f"(only `engineer` and `researcher` steps are implemented)"
            ),
        }
        # Append a placeholder summary too: `step_summaries` and `step_outcomes`
        # must stay length-aligned, or the adaptive reviewer is fed a mismatched
        # (summary, outcome) pair.
        placeholder = (
            f"### Step {n} ({step.sub_task_agent}): {step.sub_task}\n\n"
            f"(not executed — agent '{step.sub_task_agent}' not supported)"
        )
        new_summaries = state.get("step_summaries", []) + [placeholder]
        new_outcomes = state.get("step_outcomes", []) + [outcome]
        _checkpoint(state.get("work_dir"), plan, new_outcomes, new_summaries, ctx=_context(runtime))
        return {
            "step_summaries": new_summaries,
            "step_outcomes": new_outcomes,
            "step_index": n + 1,
        }
    out = _step_result(state, runtime, plan, step, n, sub_state, reassigned, started=started)
    out.update(deadline_out)
    return out


def _start_fix_step(state, runtime, plan, step, n: int):
    """Before a review's fix step runs: what an earlier pass left under its step number is moved aside
    (`_set_aside_interrupted`) and the outputs are made equal to the copy taken before the step
    (`review.before_fix_step`). None when the step can run.

    Only for the fix step whose round the state names (`fix_copy_round`): the review node took its copy in this
    invoke, or the invoke starts at the step or put it back (`review.at_start`). Its copy is then that of the outputs
    this pass has. Any other fix step runs on the outputs as they are, with nothing moved or put back: a copy that is
    not this pass's holds another pass's outputs. (`review.at_start` takes such steps out of the plan, so none is
    expected here.)

    When the copy is not the round's (`review.copy_of_round`) the step does not run and nothing is moved or changed:
    the state update of a step that failed, whose reason says so (the review node then leaves it failed and the run
    halts)."""
    from cmbagent_lg.workflow.review import before_fix_step, copy_of_round, fix_round

    wd = state["work_dir"]
    k = fix_round(plan, n)
    if state.get("fix_copy_round") != k:
        print(f"[deep_research] step {n} checks the findings of review {k}, which this pass neither made nor was "
              "resumed in: it runs on the outputs as they are, and nothing is put back from "
              f"logs/pre_review_{k}/", file=sys.stderr, flush=True)
        return None
    if copy_of_round(wd, k, n - 1) is None:
        _set_aside_interrupted(wd, n)
    res = before_fix_step(wd, plan, n)
    if "error" not in res:
        return None
    reason = (f"the step that checks the findings of review {res['round']} did not start: {res['error']}. Without "
              f"the copy of the outputs that review {res['round']} read (logs/pre_review_{res['round']}/) nothing "
              "shows whether the outputs are those or were changed by an earlier pass of this step that was "
              "stopped, so they are left as they are and no result is written from them")
    return _not_started(state, runtime, plan, step, n, reason, "review_copy_missing")


def _not_started(state, runtime, plan, step, n: int, reason: str, flag: str) -> dict:
    """The state update of step `n` when it may not start: a failed outcome with `reason` and `flag`, its summary,
    and the run record. The run then halts at it."""
    print(f"[deep_research] step {n}: {reason}", file=sys.stderr, flush=True)
    outcome = {"step_number": n, "fulfilled": False, "reason": reason, flag: True}
    head = f"### Step {n} ({step.sub_task_agent}): {step.sub_task}" if step is not None else f"### Step {n}"
    new_summaries = state.get("step_summaries", []) + [f"{head}\n\n(not started: {reason})"]
    new_outcomes = state.get("step_outcomes", []) + [outcome]
    _checkpoint(state.get("work_dir"), plan, new_outcomes, new_summaries, ctx=_context(runtime))
    return {"step_summaries": new_summaries, "step_outcomes": new_outcomes, "step_index": n + 1}


def _set_aside_interrupted(work_dir, n: int) -> int:
    """Before a review's fix step starts under step number `n`: what is on disk under that number (the scripts and
    run logs in `codebase/`, the loop transcripts, accounts, verdicts and records in `logs/`) is moved to
    `logs/step_N_interrupted_<time>/`. A fix step is new at its number, so in a run that goes from the review to the
    step there is nothing to move; what is found was left by a pass of the step that was stopped (or by another step
    that held the number), and none of it may be read as this pass's transcript, account or verdict. Nothing is
    deleted. The number of entries moved."""
    import shutil
    import time as _time

    wd = Path(work_dir)
    cb, logs = wd / "codebase", wd / "logs"
    kept = re.compile(rf"step_{n}_(try_\d+|interrupted_.+|scratch)$")
    found = [p for pat in (f"step_{n}.*", f"step_{n}_failure_*", f"step_{n}_bypassed_*", f"step_{n}_bounced_*")
             for p in cb.glob(pat)] if cb.is_dir() else []
    found += [p for p in logs.glob(f"step_{n}_*") if not kept.match(p.name)] if logs.is_dir() else []
    if not found:
        return 0
    dest = logs / f"step_{n}_interrupted_{_time.strftime('%Y%m%d-%H%M%S')}"
    k = 1
    while dest.exists():                     # two passes within a second: never onto the earlier one
        k += 1
        dest = logs / f"step_{n}_interrupted_{_time.strftime('%Y%m%d-%H%M%S')}_{k}"
    moved = 0
    for p in found:
        target = dest / "codebase" / p.name if p.parent == cb else dest / p.name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(target))
            moved += 1
        except OSError as e:
            print(f"[deep_research] could not set aside {p.name}: {e}", file=sys.stderr, flush=True)
    print(f"[deep_research] step {n}: {moved} file(s) an earlier pass left under this step's number moved to "
          f"logs/{dest.name}/", file=sys.stderr, flush=True)
    return moved


def _write_workflow_record(work_dir, plan, ctx) -> None:
    """`logs/workflow.json`: the workflow the plan runs under, why, and the loop budgets of its steps."""
    if not work_dir:
        return
    from cmbagent_lg.workflow.budgets import step_context

    sctx = step_context(ctx, plan)
    rec = {"workflow": getattr(plan, "workflow", None) or "staged (no router)",
           "reasons": getattr(plan, "workflow_reasons", None) or [],
           "requested": getattr(ctx, "workflow", None), "hint": getattr(ctx, "workflow_hint", None),
           "n_steps": len(plan.sub_tasks), "engineer_mode": getattr(sctx, "engineer_mode", None),
           "loop_budgets": {k: getattr(sctx, k, None) for k in ("engineer_loop_max_wall_s",
                                                                "engineer_loop_max_tool_calls")},
           "final_review": getattr(ctx, "final_review", None)}
    try:
        logs = Path(work_dir) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "workflow.json").write_text(json.dumps(rec, indent=1))
    except OSError as e:
        print(f"[deep_research] workflow record not written: {e}", file=sys.stderr, flush=True)


def _set_aside_loop_logs(work_dir) -> None:
    """At the start of a fresh run (no step done yet), move the loop, final-run, review and timing logs an earlier run
    left in this directory to `logs/earlier_run_<time>/`, so no account, transcript, review or time of another plan
    is read as this run's (a caller that re-plans in the same directory after a halt)."""
    if not work_dir:
        return
    import shutil
    import time as _time

    logs = Path(work_dir) / "logs"
    old = [p for pat in ("step_*_loop_attempt_*", "step_*_loop_outputs", "step_*_final_run.json", "review_round_*.json",
                         "pre_review_*", "timing.json")
           for p in logs.glob(pat)] if logs.is_dir() else []
    if not old:
        return
    dest = logs / f"earlier_run_{_time.strftime('%Y%m%d-%H%M%S')}"
    dest.mkdir(parents=True, exist_ok=True)
    for p in old:
        try:
            shutil.move(str(p), str(dest / p.name))
        except OSError as e:
            print(f"[deep_research] could not set aside {p.name}: {e}", file=sys.stderr, flush=True)
    print(f"[deep_research] {len(old)} loop/review log(s) of an earlier run moved to {dest.name}/",
          file=sys.stderr, flush=True)


def _run_sub_graph(state, runtime, plan, step, n, invoke_input):
    """Run the step's sub-graph: `(sub_state, step, plan, reassigned)`, with `sub_state` None for an agent that
    is not supported. A researcher step whose run says it needs code is run once more by the engineer. The step runs
    with the context of its plan's workflow (`workflow.budgets.step_context`)."""
    from cmbagent_lg.workflow.budgets import step_context

    ctx = step_context(runtime.context, plan, step)
    if getattr(ctx, "workflow_deadline", None) is not None:
        # The step runs under its own deadline: the time left less a reserve for each step after it.
        from cmbagent_lg.workflow import deadline as _deadline

        ctx = _deadline.step_context(ctx, len(plan.sub_tasks) - n, step, state.get("work_dir"), n)
    reassigned = None
    if step.sub_task_agent == "engineer":
        sub_state = self_debug_graph.invoke(invoke_input, context=ctx)
    elif step.sub_task_agent == "researcher":
        from cmbagent_lg.planning.agent_check import reassignment_enabled

        # Never the last step of a plan of several steps: that step is the final report, and an
        # engineer cannot write it. A single-step plan (one researcher step asked to compute) can
        # still move.
        final_report = n == len(plan.sub_tasks) and len(plan.sub_tasks) > 1
        allowed = reassignment_enabled(ctx) and not final_report
        sub_state = researcher_graph.invoke(
            {**invoke_input, "engineer_reassignment_allowed": allowed}, context=ctx)
        need = sub_state.get("needs_engineer") if allowed else None
        if need and not getattr(sub_state.get("current_step_verdict"), "fulfilled", False):
            # The researcher cannot execute code: run the step ONCE with the engineer instead
            # of spending its remaining attempts (`planning/agent_check.py`).
            reassigned = {"from": "researcher", "to": "engineer", "at": "run_time",
                          "source": need.get("source"), "matched": need.get("matched"),
                          "researcher_attempts": sub_state.get("attempts", 0)}
            print(f"[deep_research] step {n}: the researcher's {need.get('source')} says the work needs code "
                  f"({need.get('matched')!r}) → reassigned to the engineer for this step",
                  file=sys.stderr, flush=True)
            step = step.model_copy(update={"sub_task_agent": "engineer", "reassigned_from": "researcher"})
            tasks = list(plan.sub_tasks)
            tasks[n - 1] = step
            plan = plan.model_copy(update={"sub_tasks": tasks})
            sub_state = self_debug_graph.invoke({**invoke_input, "step": step}, context=ctx)
    else:
        sub_state = None
    return sub_state, step, plan, reassigned


def _step_result(state, runtime, plan, step, n, sub_state, reassigned, started=None):
    """The outcome, summary and checkpoint of a step whose sub-graph ran."""
    step_verdict = sub_state.get("current_step_verdict")
    fulfilled = bool(getattr(step_verdict, "fulfilled", False))

    # A researcher report can pass the GOAL gate yet carry a claim the
    # claim_auditor could not get revised within budget. That fails the step
    # ONLY when the claim is deterministically absent from the run's sources
    # (`claim_audit_failed`; the deliverable already carries an
    # `## UNVERIFIED CLAIMS` annotation). A surviving hard claim whose numbers
    # DO exist in the run's outputs — the auditor's meaning-level doubt, or a
    # run with `claim_audit_halts=False` — leaves the step fulfilled and is
    # surfaced as `advisory_claims`, which `analysis_status.json` lists under
    # `flagged_steps` (additive; `status` semantics unchanged).
    claim_failed = bool(sub_state.get("claim_audit_failed", False))
    if claim_failed:
        fulfilled = False

    # Engineer steps only: requirements the step evaluator judged IMPOSSIBLE with the
    # installed environment / the available data complete the step with the
    # substitution recorded, instead of the engineer spending the rest of its budget on
    # a demand nothing can satisfy (`StepVerdict.infeasible_requirements`; all-or-nothing
    # — a step with one still-fixable unmet requirement stays failed). The researcher
    # shares the schema but not the channel, so its verdicts are read exactly as before.
    substituted = (
        infeasible_substitutions(step_verdict, step, sub_state)
        if step.sub_task_agent == "engineer" and not claim_failed
        else []
    )
    # The engine's own audit of the claim (`self_debug/infeasibility_check.py`): a
    # CHECKED absence is a fact, an UNVERIFIED one is the evaluator's word. The latter is
    # allowed, but counted — more than `max_unverified_infeasible_steps` of them in one
    # plan and the run halts instead of quietly producing a paper whose every hard step
    # was declared impossible by assertion.
    audit = sub_state.get("infeasibility_check") or {}
    infeasibility_status = audit.get("status") if substituted else None
    if substituted and infeasibility_status == "unverified":
        from cmbagent_lg.self_debug.infeasibility_check import unverified_budget_spent

        if unverified_budget_spent(state.get("step_outcomes", []), runtime.context):
            print(f"[deep_research] step {n}: refusing a THIRD unverified infeasibility "
                  f"claim in this plan — halting instead of accepting it",
                  file=sys.stderr, flush=True)
            substituted = []
            infeasibility_status = "unverified_budget_spent"
    if substituted:
        fulfilled = True

    # A review's fix step never passes with numbers lost that the outputs held before it, whatever the evaluators
    # said (`workflow/fix_guard.py`; the post-run check has told the engineer which on every clean run).
    lost: list = []
    if fulfilled and _is_review_step(step):
        from cmbagent_lg.workflow import fix_guard

        lost = fix_guard.lost_by_fix(state.get("work_dir"), step)
        if lost:
            fulfilled = False

    outcome = {
        "step_number": n,
        "fulfilled": fulfilled,
        "attempts": sub_state.get("attempts", 0),
        "escalated": sub_state.get("escalated", False),
    }
    outcome.update(evaluator_outcome_fields(sub_state))
    # `grace_attempt: true` and `grace_reason` when the step was given its one extra
    # attempt (a conflict between the post-run check and the step evaluator settled on
    # the last allowed attempt); `attempts` is then `max_n_attempts + 1` at most.
    outcome.update(grace_outcome_fields(sub_state))
    if sub_state.get("loop_totals"):
        # The step's loop-engineer sessions together: calls, the token split (fresh input, cache reads, output,
        # reasoning), compactions and the compaction trigger of each session.
        outcome["loop_totals"] = dict(sub_state["loop_totals"])
    if sub_state.get("engineer_model_failures_total"):
        # Engineer calls that timed out or got a 5xx after their retry (each failed its attempt).
        outcome["engineer_model_errors"] = sub_state["engineer_model_failures_total"]
    outcome.update(_reassignment_and_input_fields(step, sub_state, reassigned))
    if substituted:
        # Reaches the run summary, the report (through the step summary above) and
        # `analysis_status.json`'s `infeasible_steps`: a step completed by substitution
        # must never read as "everything asked for was delivered".
        outcome["infeasible_requirements"] = list(substituted)
        justification = getattr(step_verdict, "infeasible_justification", None)
        if justification:
            outcome["infeasible_justification"] = justification
        # `verified_absent` | `unverified` — the difference between a checked fact and an
        # assertion, carried into `analysis_status.json` so a reader can tell them apart.
        outcome["infeasibility_status"] = infeasibility_status or "unverified"
        if audit.get("absent"):
            outcome["infeasibility_absent_symbols"] = list(audit["absent"])
        print(f"[deep_research] step {n} completed with {len(substituted)} requirement(s) "
              f"recorded as infeasible in this environment "
              f"({outcome['infeasibility_status']})", file=sys.stderr, flush=True)
    # Every input-sourced demotion the claim auditor made, carried to the status file:
    # the one model judgement that can weaken a deterministic finding is auditable.
    demotions = sub_state.get("input_sourced_demotions") or []
    if demotions:
        outcome["input_sourced_demotions"] = list(demotions)
    if fulfilled and step.sub_task_agent == "researcher":
        audit = sub_state.get("current_claim_audit")
        surviving = audit.hard() if audit is not None else []
        if surviving:
            outcome["advisory_claims"] = [c.statement for c in surviving]
    if not fulfilled:
        # Surface the most useful diagnostic.
        ev = sub_state.get("current_execution_verdict")
        sv = step_verdict
        model_reason = _engineer_model_reason(sub_state)
        if model_reason:
            # The engineer's model call failed on the step's last attempt (two in a row, or one on the attempt cap):
            # that, not the evaluator's judgement of the stand-in script or an earlier verdict, is the reason.
            outcome["reason"] = model_reason
            outcome["model_failure"] = {"role": "engineer", "reason": model_reason}
        elif claim_failed:
            audit = sub_state.get("current_claim_audit")
            hard = audit.hard() if audit is not None else []
            outcome["reason"] = (
                "unverified claims — "
                + "; ".join(c.statement for c in hard[:3])
                if hard else "unverified claims in the report"
            )
            outcome["unverified_claims"] = [c.statement for c in hard]
        elif infeasibility_status == "unverified_budget_spent":
            outcome["reason"] = (
                "refused: this plan has already passed its allowance of UNVERIFIED "
                "infeasibility claims, and this one names nothing the engine could "
                "check — "
                + (getattr(sv, "infeasible_justification", None) or "no justification")
            )
            outcome["infeasibility_status"] = infeasibility_status
        else:
            # `current_step_verdict` is written when a step is JUDGED and never
            # cleared within the step, so after a later attempt CRASHED it still
            # holds an earlier attempt's judgement. Preferring it unconditionally
            # reported the wrong cause to the operator and -- through
            # `_exhaustion_brief` -- sent the adaptive replanner after the wrong
            # problem: one project died on a 41.2 TiB allocation in a decomposition call but
            # reported a stale verdict about `n_jobs` from eight minutes earlier.
            # When the last attempt failed in EXECUTION, that failure is the reason.
            _sv_text = (
                getattr(sv, "feedback", None)
                or (getattr(sv, "unmet_requirements", None) or [None])[0]
            )
            _ev_text = getattr(ev, "error_summary", None)
            _ev_failed = getattr(ev, "status", None) == "failure"
            outcome["reason"] = (
                (_ev_text or _sv_text) if _ev_failed else (_sv_text or _ev_text)
            ) or "step not fulfilled"
        if lost:
            outcome["reason"] = fix_guard.summary(lost)
        # A step that spent its WHOLE attempt budget is the one failure the adaptive
        # replanner can answer; `route_after_review` reads this flag (and the diagnostic
        # fields beside it) instead of halting the run. See `_step_exhausted`.
        if _step_exhausted(sub_state, step, runtime.context):
            outcome["exhausted"] = True
            outcome["unmet_requirements"] = list(
                getattr(sv, "unmet_requirements", None) or [])
            # Names the API pre-flight PROVED absent from this environment — the most
            # actionable thing a rewritten plan can be told not to depend on.
            bounced = sub_state.get("api_preflight_bounced") or {}
            if bounced:
                outcome["api_preflight_findings"] = sorted(bounced)
            # The code gate's own infeasibility finding, if that is what stopped it.
            signal = sub_state.get("execution_infeasible_signal")
            if signal:
                outcome["data_infeasible"] = signal
            # With the workflow layer: redo the step, stop for resources, or halt (`exhaustion.py`).
            _assess_exhaustion(state, runtime, plan, step, n, outcome)
    if getattr(step, "redo_of", None):
        outcome["redo_of"] = dict(step.redo_of)
    if started is not None:
        _deadline_fields(state, step, n, sub_state, outcome, started)

    new_summaries = state.get("step_summaries", []) + [_build_step_summary(step, sub_state)]
    new_outcomes = state.get("step_outcomes", []) + [outcome]
    choice = (outcome.get("deadline_cut") or {}).get("version_choice")
    if choice and "error" not in outcome["deadline_cut"]["restore"]:
        # A fix step cut short was rolled back, perhaps to before an earlier fix step: that one is undone too.
        from cmbagent_lg.workflow.review import rounds_done, void_undone_fixes

        void_undone_fixes(state, new_outcomes, new_summaries, n, rounds_done(state), choice)
    # Checkpoint after every completed step so a later crash is recoverable.
    _checkpoint(state.get("work_dir"), plan, new_outcomes, new_summaries, ctx=_context(runtime))
    out = {
        "step_summaries": new_summaries,
        "step_outcomes": new_outcomes,
        "step_index": n + 1,
    }
    if reassigned:
        out["plan"] = plan          # the step now names the agent that ran it
    return out


def _deadline_fields(state, step, n: int, sub_state: dict, outcome: dict, started: float) -> None:
    """With a workflow deadline: the step's wall time, what the deadline skipped in it, and, for a step the deadline
    cut short (`deadline_reached`, not fulfilled), what its outputs are: they stay when the last run of its script
    exited 0 (`deadline.last_run_ok`); else they are put back to those of the step's latest clean run, the copy
    taken after it (`post_run_N_A`, `deadline.keep_clean_run`), when it had one; else to the backup taken before
    the step (`pre_step_N`). The step stays unfulfilled either way.
    A review's fix step is the exception: the evaluator accepts none of its runs (an accepted run ends it fulfilled),
    so its outputs do not stay, and it is rolled back as a fix step that failed (`review.restore_before_fix`) to the
    `pre_review_K` copy `fix_guard.choose_version` chooses. What was not kept, and why, goes to `not_kept` and to the
    review round's record."""
    from cmbagent_lg.workflow import deadline as _deadline

    outcome["wall_s"] = round(_deadline.now() - started, 1)
    if sub_state.get("deadline_skipped"):
        outcome["deadline_skipped"] = list(sub_state["deadline_skipped"])
    if sub_state.get("deadline_clipped"):
        outcome["deadline_clipped"] = list(sub_state["deadline_clipped"])
    if outcome.get("fulfilled") or not sub_state.get("deadline_reached"):
        return
    wd = state.get("work_dir")
    cut: dict = {"why": sub_state["deadline_reached"]}
    clean = _deadline.clean_runs(wd, n)[-1:] if wd and step.sub_task_agent == "engineer" else []
    if wd and _is_review_step(step):
        from cmbagent_lg.workflow.review import _note_round, restore_before_fix, rounds_done

        not_kept = _fix_runs_not_kept(wd, n, sub_state, clean)
        k = rounds_done(state)
        choice = restore_before_fix(wd, k)
        cut.update(kept=False, rolled_back_to=choice["version"], restore=choice.pop("restore"), version_choice=choice,
                   **({"not_kept": not_kept} if not_kept else {}))
        if not_kept:
            _note_round(Path(wd) / "logs", k, {"after_failed_fix": {**choice, "restore": cut["restore"],
                                                                    "not_kept": not_kept}})
    elif step.sub_task_agent == "engineer" and _deadline.last_run_ok(wd, n):
        cut.update(kept=True, note="its last run of its script exited 0: its outputs stay (not judged)")
    elif clean:
        from cmbagent_lg.workflow.review import restore_outputs

        res = restore_outputs(wd, clean[0])
        cut.update(kept=True, from_attempt=int(clean[0].rsplit("_", 1)[1]), restored_from=clean[0], restore=res,
                   note="its last run did not end clean: its outputs were put back to those of its latest clean run")
    elif wd:
        from cmbagent_lg.workflow.review import restore_outputs

        name = f"pre_step_{n}"
        res = restore_outputs(wd, name)
        cut.update(kept=False, rolled_back_to=name, restore=res)
    else:
        cut.update(kept=False)
    outcome["deadline_cut"] = cut
    print(f"[deep_research] step {n} cut short by the workflow deadline: "
          + (f"its outputs put back to its clean run of attempt {cut['from_attempt']}" if cut.get("restored_from")
             else "its outputs stay (last run exited 0)" if cut.get("kept")
             else f"rolled back to {cut.get('rolled_back_to')}"), file=sys.stderr, flush=True)


def _fix_runs_not_kept(wd, n: int, sub_state: dict, clean: list) -> list:
    """The clean runs of review fix step `n` that a cut at the deadline does not keep: its last run when it exited 0,
    and the copy of its latest clean run (`post_run_N_A`), each with the attempt and the step evaluator's judgement of
    it ("rejected" when `logs/step_N_verdict_failure_A.json` exists, else "not judged")."""
    from cmbagent_lg.workflow import deadline as _deadline

    def judged(attempt) -> str:
        return ("rejected by the step evaluator" if attempt and (Path(wd) / "logs" / f"step_{n}_verdict_failure_"
                                                                  f"{attempt}.json").is_file()
                else "not judged by the step evaluator")

    out = []
    if _deadline.last_run_ok(wd, n):
        a = sub_state.get("attempts")
        out.append({"version": "last run", "attempt": a,
                    "why": f"its run exited 0 and was {judged(a)}; a fix step stands only when accepted"})
    if clean:
        a = int(clean[0].rsplit("_", 1)[1])
        out.append({"version": clean[0], "attempt": a,
                    "why": f"its run exited 0 and was {judged(a)}; a fix step stands only when accepted"})
    return out


def _assess_exhaustion(state, runtime, plan, step, n: int, outcome: dict) -> None:
    """With the workflow layer on, what follows a step that ran out of budget (`deep_research/exhaustion.py`):
    `needs_resources` on the outcome when the engine's records show a budget too small for the step, `redo` when the
    step is to be revised and run again, else nothing (the run halts). The decision and its evidence go to
    `logs/step_N_exhaustion_K.json` and, in short, to the outcome's `exhaustion`. Never raises."""
    from cmbagent_lg.workflow import layer_on

    ctx = runtime.context
    if not layer_on(ctx) or step.sub_task_agent != "engineer" or _is_review_step(step):
        return
    try:
        from cmbagent_lg.deep_research import exhaustion as X
        from cmbagent_lg.workflow.budgets import step_context

        sctx = step_context(ctx, plan, step)
        redo = dict(getattr(step, "redo_of", None) or {})
        goal = redo.get("goal") or step.sub_task
        rnd = int(redo.get("round") or 0)
        ev = X.step_evidence(state.get("work_dir"), n, step, sctx)
        tries = [h.get("evidence") or {} for h in state.get("redo_history") or [] if h.get("goal") == goal]
        d = X.decide(n, ev, tries, sctx, rnd, outcome)
        if d["decision"] == "redo" and not X.redo_on(ctx):
            d = {"decision": "halt", "why": "adaptive planning is off, so the step is not revised",
                 "needs_resources": None}
        path = X.write_record(state.get("work_dir"), n, {"step": n, "goal": goal, "try": rnd + 1,
                                                         "outcome_reason": outcome.get("reason"), **d,
                                                         "evidence": ev})
        outcome["exhaustion"] = {"decision": d["decision"], "why": d["why"], "try": rnd + 1,
                                 "record": f"logs/{path.name}" if path else None}
        outcome["exhaustion_evidence"] = ev
        if d["decision"] == "needs_resources":
            outcome["needs_resources"] = d["needs_resources"]
        elif d["decision"] == "redo":
            outcome["redo"] = True
        print(f"[deep_research] step {n} ran out of budget (try {rnd + 1} of its goal): {d['decision']} — {d['why']}"
              + (f"; raise {d['needs_resources']['limit']} from {d['needs_resources']['current']} to "
                 f"{d['needs_resources']['suggested']} ({d['needs_resources']['evidence']})"
                 if d.get("needs_resources") else ""), file=sys.stderr, flush=True)
    except Exception as e:  # noqa: BLE001 - the assessment never breaks the run; the step then halts as it is
        print(f"[deep_research] step {n}: the out-of-budget assessment failed ({type(e).__name__}: {e}); the run "
              "halts here", file=sys.stderr, flush=True)


def _reassignment_and_input_fields(step: Step, sub_state: dict, reassigned: Optional[dict]) -> dict:
    """Step-outcome fields for a researcher step moved to the engineer (`reassigned`: at "plan"
    by the plan check, or at "run_time") and for the missing-input gate: `missing_input` when the
    step ended because a provided input was found nowhere, `input_searches` for every search the
    gate ran (a found location means the attempt was retried, not ended). Empty otherwise."""
    out: dict = {}
    if reassigned:
        out["reassigned"] = dict(reassigned)
    elif getattr(step, "reassigned_from", None):
        out["reassigned"] = {"from": step.reassigned_from, "to": step.sub_task_agent, "at": "plan"}
    record = sub_state.get("missing_input_record")
    if sub_state.get("unfulfillable") or record:
        rec = record or {}
        search = rec.get("search") or {}
        out["missing_input"] = {"missing": rec.get("missing"), "searched_roots": search.get("roots"),
                                "entries_seen": search.get("entries_seen"), "truncated": search.get("truncated")}
    elif sub_state.get("data_fixer_format") == "missing":
        out["missing_input"] = {"missing": None, "by": "data_fixer"}
    searches = sub_state.get("missing_input_searches")
    if searches:
        out["input_searches"] = list(searches)
    return out


# ── linear router (not wired into the graph; see `route_after_review`) ─────


def after_step(
    state: DeepResearchState, runtime: Runtime[PlanContext]
) -> str:
    """Halt on step failure; END when the plan is exhausted; else next step.

    The original linear router. The graph routes on `route_after_review`, which
    reduces to exactly this when adaptive planning is disabled.
    """
    outcomes = state.get("step_outcomes", [])
    if outcomes and not outcomes[-1].get("fulfilled", False):
        return END
    if state.get("step_index", 1) > len(state["plan"].sub_tasks):
        return END
    return "run_step"


# ══════════════════════════════════════════════════════════════════════════
# Adaptive planning — ON BY DEFAULT, gated by `PlanContext.adaptive_planning`.
#
#   run_step ─► adaptive_review ─(route_after_review)─► replan_tail ─► format_tail
#                    │ no / disabled                                        │
#                    └──────────► run_step / END ◄──── merge_plan ◄─────────┘
#                                              (route_after_merge)
#
# When adaptive planning is off (or the plan is exhausted / the step failed),
# `adaptive_review` early-returns with NO LLM call and `route_after_review`
# collapses to `after_step`. The one failure that does NOT collapse is a step that
# exhausted its attempt budget: it takes the replan branch once (bounded by the same
# `max_adaptations`) rather than halting the run — see `_replannable_exhaustion`.
#
# Termination has two INDEPENDENT backstops: the plan-length cap
# (`ctx.maximum_number_of_steps_in_plan`) enforced by `merge_plan`, and the
# max-adaptations cap (`ctx.max_adaptations`) enforced by `route_after_review`.
# ══════════════════════════════════════════════════════════════════════════


# Pinned non-lite and overridable only from the env: a lite reviewer mis-triggers
# replans and a lite replanner writes a weaker tail. `PlanContext.planner_model`
# / `plan_reviewer_model` configure the INITIAL planning loop and are ignored
# here; the formatter does use `ctx.formatter_model`.
_DEFAULT_ADAPTIVE_REVIEWER_MODEL = "gemini-3.1-pro-preview"   # critic role
_DEFAULT_ADAPTIVE_PLANNER_MODEL = "gemini-3.6-flash"          # generator role

# Used when the run context is unavailable (e.g. a router unit-tested with
# `runtime=None`). Mirrors the `PlanContext.max_adaptations` default.
_DEFAULT_MAX_ADAPTATIONS = 3


def _reviewer_model(ctx=None) -> str:
    """Model for `adaptive_review` reasoning: `PlanContext.adaptive_reviewer_model`, else the env
    override, else the non-lite default."""
    return (getattr(ctx, "adaptive_reviewer_model", None) or os.environ.get("ADAPTIVE_REVIEWER_MODEL")
            or _DEFAULT_ADAPTIVE_REVIEWER_MODEL)


def _planner_model(ctx=None) -> str:
    """Model for `replan_tail` reasoning: `PlanContext.adaptive_planner_model`, else the env
    override, else the non-lite default."""
    return (getattr(ctx, "adaptive_planner_model", None) or os.environ.get("ADAPTIVE_PLANNER_MODEL")
            or _DEFAULT_ADAPTIVE_PLANNER_MODEL)


# ── run-context helpers (tolerate runtime=None in unit tests) ──────────────


def _context(runtime) -> Optional[PlanContext]:
    """The `PlanContext` for this run, or None when called without a runtime."""
    return getattr(runtime, "context", None) if runtime is not None else None


def _max_adaptations(runtime) -> int:
    """The max-adaptations backstop for this run (ctx override or default)."""
    ctx = _context(runtime)
    return getattr(ctx, "max_adaptations", _DEFAULT_MAX_ADAPTATIONS) if ctx else _DEFAULT_MAX_ADAPTATIONS


def _available_agent_names(runtime) -> set:
    """The agent names a step may be assigned to — derived the same way
    `_build_dynamic_plan_model` / the planner does. Falls back to the default
    team when no run context is available."""
    ctx = _context(runtime)
    agents = getattr(ctx, "available_agents", None) if ctx else None
    return {name for name, _ in (agents or DEFAULT_AVAILABLE_AGENTS)}


def _step_key(step: Step) -> tuple:
    """Content identity of a step for prefix-collision de-duplication: two steps
    are 'the same work' iff sub_task, agent and bullet_points match."""
    return (step.sub_task, step.sub_task_agent, tuple(step.bullet_points))


def _last_step_failed(state: DeepResearchState) -> bool:
    outcomes = state.get("step_outcomes", [])
    return bool(outcomes) and not outcomes[-1].get("fulfilled", False)


# ── exhaustion → replan instead of halt ────────────────────────────────────
#
# A step that burns its whole engineer budget used to end the RUN: `self_debug`'s goal
# gate ENDs on exhaustion, `adaptive_review` early-returned on any failed step, and
# `route_after_review` halted. Eight projects of one fleet run died exactly there,
# spending 30% of all attempt wall-clock re-arguing with the step evaluator. The plan
# was the thing that needed rewriting, and the replanner was the one component the
# failure switched off. These two predicates re-enable it for that case only.


def _step_exhausted(sub_state: dict, step: Step, ctx) -> bool:
    """Did this step fail in a way a REWRITTEN PLAN can answer?

    Two shapes qualify:
      * it spent its whole attempt budget — the engineer kept trying and the evaluator
        kept refusing, so the requirement, not the code, is what has to change. NOTE,
        deliberately, that this does NOT care which gate did the rejecting. A step that
        crashed eight times at the CODE gate is replannable on exactly the same terms as
        one the goal gate refused eight times, and that is the point rather than an
        oversight: `StepVerdict.infeasible_requirements` only exists on the goal-gate
        path, so a crashed attempt has no infeasible channel BY CONSTRUCTION, and
        replan-on-exhaustion is the only backstop it has. On that fleet run roughly
        half of the failed attempts in these loops never produced a `StepVerdict` at all
        (case3 6 of 8, case5 4 of 8, case4 3 of 7), so a mitigation confined to the
        verdict schema would leave half the wasted wall-clock untouched;
      * the code gate stopped it on a repeated DATA infeasibility
        (`execution_infeasible_signal`, see `self_debug/data_infeasibility.py`): a fit
        that will not converge on this data is a fact about the data, and the plan is
        the only thing left that can change. It stops early, so its `attempts` are
        BELOW the cap — without this clause an early stop would halt the run sooner
        than the eight-attempt grind it replaces.

    Excluded, because a rewrite could only make them worse: a step the terminal
    `missing_input` node marked `unfulfillable` and a `data_fixer` "missing" verdict
    (the required input does not exist — replanning around it is pressure to invent a
    stand-in), the researcher's claim audit (a report with unverified numbers is not a
    planning problem), and any non-engineer step (the channel is the engineer path's).
    """
    if sub_state.get("unfulfillable"):
        return False
    if sub_state.get("loop_step_budget_spent") and getattr(step, "sub_task_agent", None) == "engineer":
        return True                           # the loops spent the step's budget: the step, not the server
    if _engineer_model_reason(sub_state):     # the model server failed, not the plan
        return False
    if sub_state.get("data_fixer_format") == "missing":
        return False
    if sub_state.get("claim_audit_failed"):
        return False
    if getattr(step, "sub_task_agent", None) != "engineer":
        return False
    if sub_state.get("execution_infeasible_signal"):
        return True
    # `max_n_attempts` itself, not the cap raised by a grace attempt: a step that was
    # granted one always runs it before it can end unfulfilled here, so its `attempts`
    # is `max_n_attempts + 1`, which this reads as a spent budget like any other.
    max_n = getattr(ctx, "max_n_attempts", 3) if ctx is not None else 3
    return sub_state.get("attempts", 0) >= max_n


def _engineer_model_reason(sub_state: dict) -> str | None:
    """Why the step's last engineer attempt had no code because its model call failed, else None: the
    consecutive failures that ended the step (`engineer_model_failed`), or a single failure on the last attempt
    the cap allowed (`engineer_model_failures` still above 0: an answered call resets it)."""
    if sub_state.get("engineer_model_failed"):
        return sub_state["engineer_model_failed"]
    if (sub_state.get("engineer_model_failures") or 0) > 0:
        return sub_state.get("engineer_model_last_error") or "the engineer model call failed on the last attempt"
    return None


def _replannable_exhaustion(state: DeepResearchState, runtime) -> bool:
    """May the last (failed) step be answered by REWRITING THE TAIL instead of halting?

    True only when adaptive planning is on, the step exhausted its budget (`exhausted`,
    stamped on the outcome by `run_step`) and the adaptation budget has room. Everything
    else halts exactly as before — a disabled-adaptive run (see
    `tests/test_adaptive_disabled.py`), a structurally unfulfillable step, a spent
    `ctx.max_adaptations`. The cap is checked HERE, before `adaptive_review`'s LLM call,
    so a run with no budget left pays nothing to discover that.
    """
    ctx = _context(runtime)
    if not getattr(ctx, "adaptive_planning", True):
        return False
    from cmbagent_lg.workflow import layer_on

    if ctx is not None and layer_on(ctx):
        return False                  # the step itself is redone (`redo_step`), never routed around
    outcomes = state.get("step_outcomes", [])
    if not outcomes or outcomes[-1].get("fulfilled", False):
        return False
    if not outcomes[-1].get("exhausted"):
        return False
    return len(state.get("adaptive_history", [])) < _max_adaptations(runtime)


def _exhaustion_brief(outcome: dict) -> str:
    """What the reviewer and the replanner are told about an exhausted step: that the
    run halts unless the tail changes, what the evaluator kept rejecting, and which
    names the environment is PROVEN not to have."""
    bits = [
        "IMPORTANT — the step just completed FAILED and the engineer cannot be sent "
        f"back to it (it used {outcome.get('attempts')} attempt(s)). The run HALTS here "
        "unless the remaining plan is rewritten, so that is the decision in front of "
        "you: a tail that reaches the overall task another way, or the halt."
    ]
    reason = outcome.get("reason")
    if reason:
        bits.append(f"The evaluator's last reason: {reason}")
    unmet = outcome.get("unmet_requirements") or []
    if unmet:
        bits.append("Requirements it kept rejecting:\n"
                    + "\n".join(f"  - {u}" for u in unmet))
    signal = outcome.get("data_infeasible")
    if signal:
        bits.append(
            "The failure was a property of the DATA, not a code fault — the engine "
            f"classified it as `{signal}` and stopped retrying because the same fault "
            "came back. Retrying the same design cannot fix it: the rewritten tail has "
            "to ask for something the data can actually support (a simpler model, "
            "fewer interaction terms, pooled categories, or the quantity dropped and "
            "reported as unestimable).")
    findings = outcome.get("api_preflight_findings") or []
    if findings:
        bits.append(
            "The pre-execution API check PROVED these names absent from the installed "
            "environment, so nothing in a rewritten tail may depend on them:\n"
            + "\n".join(f"  - {f}" for f in findings))
    bits.append(
        "Re-proposing the failed step as written will fail the same way. Prefer a tail "
        "that reaches the goal with what IS installed and what the data actually "
        "contains — a different method, a simpler quantity, or dropping an impossible "
        "requirement and saying so. Never propose fabricating or substituting data, and "
        "never propose deleting what earlier steps produced.")
    return "\n\n".join(bits)


_FORMATTER_SYS_REVIEW = (
    "You are a formatter. Convert the reviewer's prose into an AdaptiveReview "
    "object. Preserve the decision and every recommendation. Do not invent new "
    "facts. If needs_adaptation is not explicitly stated, infer it conservatively "
    "(default to False when unclear)."
)
_FORMATTER_SYS_TAIL = (
    "You are a formatter. Convert the planner's prose into a Plan object (an "
    "ordered list of steps). Preserve every step, its agent, and its instructions. "
    "Do not invent new facts. If a field is not explicitly stated, infer it "
    "conservatively from context."
)


# ── adaptive review ────────────────────────────────────────────────────────


@timed_node("adaptive_review")
def adaptive_review(
    state: DeepResearchState, runtime: Runtime[PlanContext]
) -> DeepResearchState:
    """Decide whether the remaining plan should be rewritten after this step.

    EARLY-RETURN (no LLM call, no state change) when adaptive planning is off or
    there is nothing to review — plan exhausted / last step just ran, or the step
    failed and the run will halt.

    The ONE exception is a step that failed by exhausting its attempt budget
    (`_replannable_exhaustion`): the run halts unless the tail is rewritten, so this is
    precisely when the replanner is needed, and the review runs even with no tail left
    — a rewritten tail may be what finishes the task. `merge_plan`'s length cap and
    `ctx.max_adaptations` still bound it, and halt remains the fallback when the
    reviewer has nothing to change.

    Otherwise a critic reasoning model writes a PROSE assessment and a formatter
    structures it into `AdaptiveReview`. Fail-safe: any failure ⇒ a
    no-adaptation verdict so the run simply continues.
    """
    ctx = _context(runtime)
    plan = state["plan"]
    if state.get("review_inserted"):
        # The independent review has just inserted the step that checks its findings: run it as it is.
        return {"adaptive_review": None, "review_inserted": False}

    exhausted = _replannable_exhaustion(state, runtime)
    if getattr(ctx, "workflow_deadline", None) is not None and _deadline_gate(state, runtime, "run_step") != "run_step":
        return {}                       # no step can start before the workflow deadline: nothing to review
    if not getattr(ctx, "adaptive_planning", True) or (   # disabled → zero-overhead
        not exhausted
        and (
            state.get("step_index", 1) > len(plan.sub_tasks)  # exhausted / last step
            or _last_step_failed(state)                       # step failed → run halts
        )
    ):
        return {}

    n_done = state.get("step_index", 1) - 1                  # steps executed so far
    remaining = plan.sub_tasks[n_done:]                      # the tail not yet run
    last_summary = (state.get("step_summaries") or ["(no summary)"])[-1]
    last_outcome = (state.get("step_outcomes") or [{}])[-1]
    remaining_fmt = (
        Plan(sub_tasks=remaining).format() if remaining else "(no steps remain)"
    )

    # Critic reasoning model → PROSE assessment (guarded: a provider error or
    # refusal must never abort the run).
    prose = None
    try:
        reasoner = chat_model(_reviewer_model(ctx), "critic")
        msg = reasoner.invoke(
            [
                SystemMessage(adaptive_reviewer_instructions(ctx)),
                HumanMessage(adaptive_reviewer_user(
                    last_summary, last_outcome, remaining_fmt,
                    # Only on the exhaustion path; None leaves the prompt unchanged.
                    failure_block=_exhaustion_brief(last_outcome) if exhausted else None,
                )),
            ],
            config={"tags": ["adaptive_review"]},
        )
        prose = msg.text
    except Exception as e:  # noqa: BLE001 — a bad review must not kill the run
        print(f"[adaptive_review] reasoning failed — fail-safe (no adaptation): {e}",
              file=sys.stderr, flush=True)
        prose = None
    if not prose:
        return {"adaptive_review": AdaptiveReview(
            needs_adaptation=False, recommendations=[],
            reason="review reasoning failed — fail-safe: continue")}

    # Formatter structures the prose into AdaptiveReview (fail-safe).
    review = None
    try:
        structured = _formatter(ctx).with_structured_output(AdaptiveReview)
        review = structured.invoke(
            [SystemMessage(_FORMATTER_SYS_REVIEW), HumanMessage(prose)],
            config={"tags": ["format_adaptive_review"]},
        )
    except Exception as e:  # noqa: BLE001 — a parse failure must not kill the run
        print(f"[adaptive_review] formatter failed — fail-safe (no adaptation): {e}",
              file=sys.stderr, flush=True)
        review = None
    if review is None:
        review = AdaptiveReview(
            needs_adaptation=False, recommendations=[],
            reason="review failed — fail-safe: continue")
    return {"adaptive_review": review}


# ── tail replan (PROSE) ────────────────────────────────────────────────────


@timed_node("replan_tail")
def replan_tail(
    state: DeepResearchState, runtime: Runtime[PlanContext]
) -> DeepResearchState:
    """Rewrite the remaining steps in light of the recommendations — PROSE only.

    The generator reasoning model writes prose; `format_tail` structures it into
    a `Plan`. The reasoning model NEVER calls `with_structured_output` directly.
    """
    ctx = _context(runtime)
    plan = state["plan"]
    n_done = state.get("step_index", 1) - 1
    remaining = plan.sub_tasks[n_done:]
    review = state["adaptive_review"]
    # The replanner is told the same thing the reviewer was when the tail is being
    # rewritten BECAUSE a step ran out of attempts, not because a result suggested a
    # better next step.
    last_outcome = (state.get("step_outcomes") or [{}])[-1]
    failure_block = (
        _exhaustion_brief(last_outcome)
        if _replannable_exhaustion(state, runtime) else None
    )

    # Bound the replanner's completed-steps context exactly as run_step bounds
    # the carryover, so up to `max_adaptations` re-plans don't each re-send every
    # prior summary in full.
    _summaries, _ = _bound_summaries(
        list(state.get("step_summaries", [])),
        getattr(ctx, "carryover_recent_full", None),
    )
    completed_fmt = "\n".join(_summaries) or "(none)"
    remaining_fmt = (
        Plan(sub_tasks=remaining).format() if remaining else "(no steps remain)"
    )

    # The replanner is not given the caller's planner instructions, so what a researcher step may
    # be asked for is stated here; "" without a researcher.
    from cmbagent_lg.planning.prompts import researcher_files_rule

    try:
        reasoner = chat_model(_planner_model(ctx), "generator")
        msg = reasoner.invoke(
            [
                SystemMessage(adaptive_replanner_instructions(ctx) + researcher_files_rule(ctx, "\n\n{}")),
                HumanMessage(
                    adaptive_replanner_user(completed_fmt, remaining_fmt,
                                            review.recommendations,
                                            failure_block=failure_block,
                                            step_budget=_free_slots(ctx, n_done, plan))
                ),
            ],
            config={"tags": ["replan_tail"]},
        )
        raw = msg.text
    except Exception as e:  # noqa: BLE001 — a failed replan is a no-op, never a crash
        print(f"[replan_tail] reasoning failed — fail-safe (keep existing tail): {e}",
              file=sys.stderr, flush=True)
        raw = ""
    return {"raw_tail": raw}


# ── tail formatter (PROSE → Plan) ──────────────────────────────────────────


@timed_node("format_tail")
def format_tail(
    state: DeepResearchState, runtime: Runtime[PlanContext]
) -> DeepResearchState:
    """Structure the replanner's prose tail into a `Plan` (`new_tail`).

    Reuses `format_plan`'s dynamic-agent structured-output path (the formatter
    constrains `sub_task_agent` to `Literal[*ctx.available_agents]`). On a parse
    failure — or on empty prose from `replan_tail` — emits an empty tail, which
    `merge_plan` treats as "keep the existing remaining tail".
    """
    raw = state.get("raw_tail")
    if raw is None:
        # A caller/test set `new_tail` directly without prose — pass through
        # unchanged; do not clobber the tail.
        return {}
    if not raw:
        # `replan_tail` ran but its reasoning failed. Empty tail → merge_plan
        # keeps the existing remaining tail.
        return {"new_tail": Plan(sub_tasks=[])}

    ctx = _context(runtime)
    try:
        DynPlan = _build_dynamic_plan_model(ctx.available_agents)
        structured = _formatter(ctx).with_structured_output(DynPlan)
        dyn = structured.invoke(
            [SystemMessage(_FORMATTER_SYS_TAIL), HumanMessage(raw)],
            config={"tags": ["format_tail"]},
        )
        # The plan check of `format_plan`, on the replanned tail (whose last step is the
        # plan's last step, the final report).
        from cmbagent_lg.planning.agent_check import reassign_code_steps

        tail, _ = reassign_code_steps(Plan(**dyn.model_dump()), ctx, label="format_tail")
        from cmbagent_lg.planning.plan_numbers import annotate_plan

        return {"new_tail": annotate_plan(tail, ctx)}
    except Exception as e:  # noqa: BLE001 — a parse failure is a no-op, never a crash
        print(f"[format_tail] formatter failed — fail-safe (keep existing tail): {e}",
              file=sys.stderr, flush=True)
        return {"new_tail": Plan(sub_tasks=[])}


# ── merge ──────────────────────────────────────────────────────────────────


@timed_node("merge_plan")
def merge_plan(
    state: DeepResearchState, runtime: Runtime[PlanContext]
) -> DeepResearchState:
    """Splice the fixed completed prefix and the (validated, bounded) replanned tail.

    Applies, IN ORDER, the merge-time safety rules:
      1. an empty replan tail is a NO-OP — keep the existing remaining tail
         rather than collapsing the plan to just the completed prefix;
      2. reject a replan whose steps name an unknown agent (such a step would
         dead-end) — keep the prior remaining tail;
      3. drop any new-tail step content-identical to a completed (frozen) prefix
         step, so already-done work is never re-executed;
      4. bound the merged length by `ctx.maximum_number_of_steps_in_plan`,
         cutting the TAIL only (the frozen prefix is never touched). The cut keeps the
         step(s) that write the task's final deliverable (else the tail's last step) and
         drops from the middle (`deliverables.fit_tail`); every cut is recorded in
         `adaptive_history` ("truncation") and logged with the dropped steps.

    The cap bounds the plan's OWN steps. The steps the engine inserted to check an independent
    review's findings (`kind == "review"`, `workflow/review.py`) are bounded by
    `ctx.review_rounds`, one per round at most, and take no slot: counting them as completed
    steps left no slot for the rest of the plan, and the replanned Results step was cut after
    two review rounds. When no slot is free while steps of the plan remain, the replan is
    REFUSED and the remaining steps run as they are (recorded as "refused"): a cut to zero
    would drop the step that writes the deliverable.

    The run and status records are written again with the merged plan (`_checkpoint`), so
    `analysis_status.json` never describes a plan the run no longer has.
    """
    ctx = _context(runtime)
    plan = state["plan"]
    n_done = state.get("step_index", 1) - 1                  # steps executed so far
    completed_prefix = plan.sub_tasks[:n_done]              # held fixed
    existing_tail = list(plan.sub_tasks[n_done:])           # current remaining

    # `step_outcomes` is a PLAIN-REPLACE channel: after n_done executed steps it
    # holds exactly n_done outcomes. Catch a reducer change here rather than
    # silently mis-freezing the prefix. (Skipped when a caller — e.g. a focused
    # merge unit test — didn't thread outcomes through.)
    outcomes = state.get("step_outcomes")
    if outcomes is not None:
        assert len(outcomes) == n_done, (
            f"step_outcomes/step_index desync: len={len(outcomes)} != n_done={n_done} "
            "(step_outcomes must stay a plain-replace channel)"
        )

    new_tail = list(state["new_tail"].sub_tasks)

    if not new_tail:
        # Empty replan — no-op, keep the existing tail.
        new_tail = list(existing_tail)
    elif any(s.sub_task_agent not in _available_agent_names(runtime) for s in new_tail):
        # Unknown agent in the tail — reject the whole replan.
        new_tail = list(existing_tail)
    else:
        # Strip any step that re-adds already-completed (frozen) work.
        prefix_keys = {_step_key(s) for s in completed_prefix}
        new_tail = [s for s in new_tail if _step_key(s) not in prefix_keys]
        if not new_tail:
            # De-dup emptied the tail — fall back to the no-op (never collapse).
            new_tail = list(existing_tail)

    merged_tasks = list(completed_prefix) + new_tail

    # Enforce the plan-length cap on the tail (never the prefix). The step that writes the
    # task's deliverable is kept and the cut is made in the middle: a cut from the END
    # dropped exactly that step (the replanner puts it last), leaving runs with no answer.
    # Only the plan's own steps count: review check steps are bounded by `review_rounds`.
    cap = getattr(ctx, "maximum_number_of_steps_in_plan", None) if ctx else None
    truncation = None
    refused = None
    own_done = _own_count(completed_prefix)
    review_done = len(completed_prefix) - own_done
    if cap is not None and _own_count(merged_tasks) > cap:
        keep = max(cap - own_done, 0)
        if keep == 0 and existing_tail:
            # No slot is free while steps of the plan remain (a plan already at its cap): a cut
            # would keep none of the tail and drop the step that writes the deliverable. The
            # replan is refused and the remaining steps run as planned.
            proposed = [s.sub_task for s in new_tail]
            new_tail = list(existing_tail)
            if proposed != [s.sub_task for s in existing_tail]:
                refused = {
                    "reason": (f"no free slot: the plan's {own_done} completed step(s) fill the cap of "
                               f"{cap}, and {len(existing_tail)} step(s) of the plan remain"),
                    "cap": cap, "completed": own_done, "review_steps_done": review_done,
                    "proposed": proposed,
                }
                print(f"[merge_plan] replan refused: {refused['reason']}; the remaining step(s) run as "
                      "planned: " + "; ".join(_one_line(s.sub_task) for s in existing_tail),
                      file=sys.stderr, flush=True)
        else:
            names = task_deliverables(getattr(ctx, "main_task", None))
            # Review check steps in the tail (none in a replanner's tail) are kept in place.
            own_ix = [i for i, st in enumerate(new_tail) if not _is_review_step(st)]
            fit = fit_tail([new_tail[i] for i in own_ix], keep, names)
            truncation = {
                "cap": cap,
                "completed": own_done,
                "slots": keep,
                "proposed": len(own_ix),
                "deliverables": names,
                "kept": [{"tail_index": own_ix[i] + 1, "sub_task": st.sub_task} for i, st in fit.kept],
                "dropped": [{"tail_index": own_ix[i] + 1, "sub_task": st.sub_task} for i, st in fit.dropped],
                "kept_as_final": [own_ix[i] + 1 for i, _ in fit.final],
                "final_reason": ("names a deliverable of the task" if fit.final_named
                                 else "last step of the proposed tail" if fit.final else None),
            }
            if review_done:
                truncation["review_steps_done"] = review_done
            dropped_ix = {own_ix[i] for i, _ in fit.dropped}
            new_tail = [st for i, st in enumerate(new_tail) if i not in dropped_ix]
            print(f"[merge_plan] the replanned tail has {truncation['proposed']} step(s) and "
                  f"{keep} slot(s) remain (cap {cap}, {own_done} completed"
                  + (f", and {review_done} review check step(s), which take no slot" if review_done else "")
                  + "): kept "
                  + (", ".join(f"#{k['tail_index']}" for k in truncation["kept"]) or "none")
                  + (f" (#{', #'.join(str(i) for i in truncation['kept_as_final'])} as the final "
                     f"step: {truncation['final_reason']})" if truncation["kept_as_final"] else "")
                  + "; dropped " + "; ".join(f"#{d['tail_index']} {_one_line(d['sub_task'])}"
                                             for d in truncation["dropped"]),
                  file=sys.stderr, flush=True)
        merged_tasks = list(completed_prefix) + new_tail

    merged = state["plan"].model_copy(update={"sub_tasks": merged_tasks})   # keeps the workflow fields

    history = list(state.get("adaptive_history", []))
    entry = {
        "after_step": n_done,
        "recommendations": list(state["adaptive_review"].recommendations),
        # Audit trail of what the adaptation swapped.
        "old_tail": [s.sub_task for s in existing_tail],
        "new_tail": [s.sub_task for s in new_tail],
    }
    if truncation is not None:
        entry["truncation"] = truncation
    if refused is not None:
        entry["refused"] = refused
    history.append(entry)
    if outcomes is not None:
        # The plan changed after the last step's checkpoint: write the records again, or a run that
        # ends here leaves a status computed on the plan of before the merge.
        _checkpoint(state.get("work_dir"), merged, list(outcomes),
                    list(state.get("step_summaries") or []), ctx=_context(runtime))
    return {"plan": merged, "adaptive_history": history}


def _is_review_step(step) -> bool:
    """A step the engine inserted to check an independent review's findings (`workflow/review.py`)."""
    return getattr(step, "kind", None) == "review"


def _own_count(steps) -> int:
    """The plan's own steps among `steps`: the step cap bounds these, not the review check steps."""
    return sum(1 for s in steps if not _is_review_step(s))


def _one_line(text: str, limit: int = 160) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _free_slots(ctx, n_done: int, plan: Optional[Plan] = None) -> Optional[tuple]:
    """`(cap, slots)` for the replanner: the plan cap and how many steps the new tail may have
    (completed steps are frozen; review check steps among them take no slot, as in
    `merge_plan`), or None when the plan has no cap."""
    cap = getattr(ctx, "maximum_number_of_steps_in_plan", None) if ctx else None
    if cap is None:
        return None
    done = _own_count(plan.sub_tasks[:n_done]) if plan is not None else n_done
    return cap, max(cap - done, 0)


# ── redo a step that ran out of budget (workflow layer) ────────────────────


def _redo_brief(outcome: dict) -> str:
    """What the replanner is told about the failed try: the reason, the unmet requirements and what the engine
    recorded of its runs and loops (`exhaustion.step_evidence`)."""
    bits = []
    if outcome.get("reason"):
        bits.append(f"Why it stopped: {outcome['reason']}")
    unmet = outcome.get("unmet_requirements") or []
    if unmet:
        bits.append("Requirements still unmet:\n" + "\n".join(f"  - {u}" for u in unmet))
    ev = outcome.get("exhaustion_evidence") or {}
    if ev:
        bits.append(f"Runs of the step's script: {ev.get('n_runs', 0)}; stopped at the execution timeout: "
                    f"{ev.get('timeouts_at_limit', 0)}.")
        for i, lp in enumerate(ev.get("loops") or [], 1):
            bits.append(f"Engineer session {i}: ended by {lp.get('stop')}, {lp.get('model_calls')} model calls, "
                        f"{lp.get('runs')} run(s) of the script ({lp.get('runs_ok')} clean), files written: "
                        + (", ".join(lp.get("written") or []) or "none")
                        + (f"; went in circles: {'; '.join(lp['circles'])}" if lp.get("circles") else ""))
    if outcome.get("data_infeasible"):
        bits.append(f"The data could not support the design ({outcome['data_infeasible']}): ask for what it supports.")
    findings = outcome.get("api_preflight_findings") or []
    if findings:
        bits.append("Names proven absent from the installed environment: " + ", ".join(findings))
    return "\n".join(bits) or "(no record)"


def _set_aside_try(work_dir, n: int, rnd: int) -> None:
    """Move what step `n`'s failed try left under its step number (its scripts and run logs in `codebase/`, its loop
    transcripts, accounts, verdicts and records in `logs/`) to `codebase/step_N_try_K*` and `logs/step_N_try_K/`, so
    the step that redoes it starts clean under the same number and the failed try stays on disk. Data files stay."""
    if not work_dir:
        return
    import shutil

    wd = Path(work_dir)
    cb, logs = wd / "codebase", wd / "logs"
    for p in list(cb.glob(f"step_{n}.*")) + list(cb.glob(f"step_{n}_failure_*")) + list(cb.glob(f"step_{n}_bypassed_*")):
        try:
            p.rename(cb / p.name.replace(f"step_{n}", f"step_{n}_try_{rnd}", 1))
        except OSError:
            pass
    dest = logs / f"step_{n}_try_{rnd}"
    for p in list(logs.glob(f"step_{n}_*")) if logs.is_dir() else []:
        if p == dest or re.match(rf"step_{n}_(try_\d+|exhaustion_\d+\.json)$", p.name):
            continue
        try:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest / p.name))
        except OSError:
            pass


@timed_node("redo_step")
def redo_step(state: DeepResearchState, runtime: Runtime[PlanContext]) -> DeepResearchState:
    """Revise the step that just ran out of budget and run it again (workflow layer; `exhaustion.py`, rule A).

    The replanner writes a replacement for THAT step (the same goal: one step, or a few smaller ones within the plan's
    free slots, at least one), the formatter structures it, and the plan becomes the completed steps, the
    replacement, then the later steps unchanged. The failed try's outcome and summary leave the run's records (it is
    not done, and the replacement must do it) and go to `redo_history` and `logs/redo_history.json`; its files under
    its step number are set aside (`_set_aside_try`). A replacement that cannot be written or structured is the failed
    step itself with a note to take a simpler approach. Bounded by `max_step_redos` per goal (`exhaustion.decide`)."""
    ctx = _context(runtime)
    plan = state["plan"]
    n = state.get("step_index", 1) - 1
    failed = plan.sub_tasks[n - 1]
    outcomes = list(state.get("step_outcomes") or [])
    summaries = list(state.get("step_summaries") or [])
    outcome = outcomes[-1] if outcomes else {}
    redo = dict(getattr(failed, "redo_of", None) or {})
    goal = redo.get("goal") or failed.sub_task
    rnd = int(redo.get("round") or 0) + 1
    cap = getattr(ctx, "maximum_number_of_steps_in_plan", None) if ctx else None
    room = 3 if cap is None else max(1, min(3, cap - _own_count(plan.sub_tasks) + 1))
    brief = _redo_brief(outcome)
    parts: list = []
    try:
        from cmbagent_lg.deep_research.prompts import step_redo_instructions, step_redo_user
        from cmbagent_lg.planning.prompts import researcher_files_rule

        done, _ = _bound_summaries(summaries[:-1], getattr(ctx, "carryover_recent_full", None))
        later = plan.sub_tasks[n:]
        msg = chat_model(_planner_model(ctx), "generator").invoke(
            [SystemMessage(step_redo_instructions(ctx) + researcher_files_rule(ctx, "\n\n{}")),
             HumanMessage(step_redo_user("\n".join(done) or "(none)", Plan(sub_tasks=[failed]).format(),
                                         Plan(sub_tasks=later).format() if later else "(none)", brief, room))],
            config={"tags": ["redo_step"]})
        raw = msg.text
        if raw:
            DynPlan = _build_dynamic_plan_model(ctx.available_agents)
            dyn = _formatter(ctx).with_structured_output(DynPlan).invoke(
                [SystemMessage(_FORMATTER_SYS_TAIL), HumanMessage(raw)], config={"tags": ["format_redo_step"]})
            names = _available_agent_names(runtime)
            parts = [st for st in Plan(**dyn.model_dump()).sub_tasks if st.sub_task_agent in names][:room]
    except Exception as e:  # noqa: BLE001 - a failed revision runs the step again with a note
        print(f"[redo_step] the revision failed ({type(e).__name__}: {e}); the step runs again as it is, with a "
              "note", file=sys.stderr, flush=True)
        parts = []
    if not parts:
        parts = [failed.model_copy(update={"bullet_points": list(failed.bullet_points) + [
            f"An earlier try of this step ran out of its budget ({_one_line(str(outcome.get('reason') or ''), 300)}). "
            "Take a simpler approach: compute and save the results in smaller parts, and reuse what is on disk."]})]
    parts = [s.model_copy(update={"redo_of": {"goal": goal, "round": rnd, "of_step": n, "part": i, "parts": len(parts),
                                              "reason": _one_line(str(outcome.get("reason") or ""), 300)}})
             for i, s in enumerate(parts, 1)]
    _set_aside_try(state.get("work_dir"), n, rnd)
    record = {"step": n, "goal": goal, "round": rnd, "failed_step": failed.sub_task,
              "reason": outcome.get("reason"), "evidence": outcome.get("exhaustion_evidence") or {},
              "replaced_by": [s.sub_task for s in parts], "outcome": outcome,
              "set_aside": {"codebase": f"codebase/step_{n}_try_{rnd}*", "logs": f"logs/step_{n}_try_{rnd}/"}}
    history = list(state.get("redo_history") or []) + [record]
    new_plan = plan.model_copy(update={"sub_tasks": list(plan.sub_tasks[:n - 1]) + parts + list(plan.sub_tasks[n:])})
    if state.get("work_dir"):
        try:
            logs = Path(state["work_dir"]) / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "redo_history.json").write_text(json.dumps(history, indent=1, default=str))
        except OSError:
            pass
    print(f"[redo_step] step {n} ran out of budget: revised (round {rnd} of its goal) into {len(parts)} step(s): "
          + "; ".join(_one_line(s.sub_task, 100) for s in parts), file=sys.stderr, flush=True)
    _checkpoint(state.get("work_dir"), new_plan, outcomes[:-1], summaries[:-1], ctx=_context(runtime))
    return {"plan": new_plan, "step_index": n, "step_outcomes": outcomes[:-1], "step_summaries": summaries[:-1],
            "redo_history": history, "adaptive_review": None}


def route_after_redo(state: DeepResearchState, runtime: Runtime[PlanContext]) -> str:
    """The revised step runs next (unless the workflow deadline leaves no time for it: `_deadline_gate`)."""
    return _deadline_gate(state, runtime, "run_step")


# ── workflow deadline (`workflow/deadline.py`) ─────────────────────────────


def _deadline_gate(state, runtime, target: str) -> str:
    """`target`, or "deadline_stop" when the run has a workflow deadline and either the last step was cut short by it
    or `target` (a step, a redo, a replan) cannot start in the time left (`deadline.can_start`). Without a deadline,
    `target` always."""
    ctx = _context(runtime)
    if getattr(ctx, "workflow_deadline", None) is None:
        return target
    outcomes = state.get("step_outcomes") or []
    if outcomes and isinstance(outcomes[-1], dict) and outcomes[-1].get("deadline_cut"):
        return "deadline_stop"
    if state.get("deadline_review_unapplied"):
        return "deadline_stop"                  # a review's findings with no time to fix them
    if target == END:
        return target
    from cmbagent_lg.workflow import deadline as _deadline

    plan = state["plan"]
    n = state.get("step_index", 1) - (1 if target in ("redo_step", "replan_tail") else 0)
    step = plan.sub_tasks[n - 1] if 1 <= n <= len(plan.sub_tasks) else None
    ok, _ = _deadline.can_start(ctx, step, state.get("work_dir"), n)
    return target if ok else "deadline_stop"


@timed_node("deadline_stop")
def deadline_stop(state: DeepResearchState, runtime: Runtime[PlanContext]) -> DeepResearchState:
    """The stop at the workflow deadline: the outputs of the completed steps stay (a step cut short was kept or
    rolled back when it ended, `_deadline_fields`); what the deadline skipped is recorded (the step, redo or replan
    that could not start, with every attempt and review round skipped before); `logs/deadline.json`,
    `deep_research_run.json` and `analysis_status.json` get the stop's record (`deadline.stop_record`), the last as a
    stop for resources with limit "workflow_deadline" and the estimate of the time the analysis would have needed."""
    from cmbagent_lg.workflow import deadline as _deadline

    ctx = _context(runtime)
    plan = state["plan"]
    outcomes = list(state.get("step_outcomes") or [])
    events = list(state.get("deadline_events") or [])
    for o in outcomes:
        if isinstance(o, dict):
            events += [e for e in o.get("deadline_skipped") or [] if e not in events]
    last = outcomes[-1] if outcomes and isinstance(outcomes[-1], dict) else None
    unapplied = state.get("deadline_review_unapplied")
    if unapplied:
        why = (f"review findings, no time to fix: review round {unapplied.get('round')} after step "
               f"{unapplied.get('after_step')} found {len(unapplied.get('findings') or [])} and "
               f"{unapplied.get('seconds_left')} s were left, less than a fix step needs")
        events.append({"what": "review fix step", "round": unapplied.get("round"),
                       "after_step": unapplied.get("after_step"), "why": why})
    elif last is not None and last.get("deadline_cut"):
        why = str(last["deadline_cut"].get("why") or "workflow deadline")
    else:
        n_next = state.get("step_index", 1)
        if last is not None and not last.get("fulfilled") and last.get("redo"):
            what, n_at = "redo", n_next - 1
        elif last is not None and not last.get("fulfilled"):
            what, n_at = "replan", n_next - 1
        else:
            what, n_at = "step", n_next
        step = plan.sub_tasks[n_at - 1] if 1 <= n_at <= len(plan.sub_tasks) else None
        why = _deadline.can_start(ctx, step, state.get("work_dir"), n_at)[1] or "workflow deadline"
        events.append({"what": what, "step": n_at, "why": why})
    rec = _deadline.stop_record(ctx, {**state, "deadline_events": events}, why, state.get("workflow_started_at"))
    if state.get("work_dir"):
        try:
            logs = Path(state["work_dir"]) / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "deadline.json").write_text(json.dumps(rec, indent=1, default=str))
        except OSError as e:
            print(f"[deep_research] deadline record not written: {e}", file=sys.stderr, flush=True)
    _checkpoint(state.get("work_dir"), plan, outcomes, list(state.get("step_summaries") or []), ctx=ctx,
                deadline=rec)
    print(f"[deep_research] STOPPED AT THE WORKFLOW DEADLINE: {why}; completed step(s) "
          f"{rec['completed_steps']}; about {rec['estimate_s']} s more would have been needed",
          file=sys.stderr, flush=True)
    return {"deadline_stop": rec, "deadline_events": events}


# ── adaptive routers ───────────────────────────────────────────────────────


def route_after_review(state: DeepResearchState, runtime: Runtime[PlanContext]) -> str:
    """`_route_after_review`, through the workflow deadline's gate (`_deadline_gate`)."""
    return _deadline_gate(state, runtime, _route_after_review(state, runtime))


def _route_after_review(state: DeepResearchState, runtime: Runtime[PlanContext]) -> str:
    """Halt on failure / when the plan is exhausted; else adapt-or-advance.

    With adaptive planning disabled (`state["adaptive_review"]` absent) this
    reduces to exactly `after_step`. Adapt-or-advance is gated by two backstops:
    the max-adaptations cap (`ctx.max_adaptations`), and the empty-
    recommendations guard — `needs_adaptation=True` with nothing actionable is
    treated as "no adaptation".

    One failure is NOT an unconditional halt: a step that exhausted its attempt budget
    (`_replannable_exhaustion`) gets one pass at the replanner first, since rewriting
    the tail is the only thing left that can finish the task. HALT STAYS THE FALLBACK —
    adaptive planning off, no replan budget, a structurally unfulfillable step, or a
    reviewer with nothing to change all end the run here, exactly as before.
    """
    outcomes = state.get("step_outcomes", [])
    last_failed = bool(outcomes) and not outcomes[-1].get("fulfilled", False)
    if last_failed and outcomes[-1].get("needs_resources"):
        return END                    # a budget must be raised: a stop for the operator
    if last_failed and outcomes[-1].get("redo"):
        return "redo_step"
    replannable = last_failed and _replannable_exhaustion(state, runtime)
    if last_failed and not replannable:
        return END
    if not last_failed and state.get("step_index", 1) > len(state["plan"].sub_tasks):
        return END
    # Max-adaptations backstop — stop adapting once the cap is reached. Unreachable
    # while `last_failed` (the cap is part of `_replannable_exhaustion`), but kept
    # explicit so the two cannot drift apart.
    if len(state.get("adaptive_history", [])) >= _max_adaptations(runtime):
        return END if last_failed else "run_step"
    review = state.get("adaptive_review")
    # Only adapt when the reviewer both asked to AND gave something to act on.
    if (
        review is not None
        and getattr(review, "needs_adaptation", False)
        and getattr(review, "recommendations", None)
    ):
        return "replan_tail"
    return END if last_failed else "run_step"


def route_after_merge(state: DeepResearchState, runtime: Runtime[PlanContext]) -> str:
    """After merging the new tail, continue executing unless nothing remains (or the workflow deadline leaves no
    time: `_deadline_gate`)."""
    if state.get("step_index", 1) > len(state["plan"].sub_tasks):
        return END
    return _deadline_gate(state, runtime, "run_step")


__all__ = [
    "run_step",
    "deadline_stop",
    "redo_step",
    "route_after_redo",
    "after_step",
    "adaptive_review",
    "replan_tail",
    "format_tail",
    "merge_plan",
    "route_after_review",
    "route_after_merge",
]
