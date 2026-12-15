"""Local persistence for the planning and deep_research modules.

Only the final plan is written to disk — telemetry lives in langfuse. The plan is
the input to a downstream control phase, so its shape matches
`cmbagent/agents/planning/planner_response_evaluator.save_final_plan()`:

    {
      "sub_tasks": [
        {
          "sub_task": "...",
          "sub_task_agent": "...",
          "bullet_points": [...],
          "code_execution_timeout": null
        },
        ...
      ]
    }

ANALYSIS STATUS CONTRACT — `{work_dir}/logs/analysis_status.json`
------------------------------------------------------------------
Written by `save_analysis_status` at EVERY deep_research checkpoint (before step 1
runs, then after each step and after each merge of a replanned tail, next to
`deep_research_run.json`), so a caller can tell
a finished analysis from a halted or still-running one WITHOUT parsing the run
summary or guessing from the shape of downstream files. Denario's results stage
previously had no such signal: a halted run's step-summary dump was written as
`results.md` and consumed as if it were a report (298 of 465 iterations of one fleet run).

    {
      "status":           "in_progress" | "halted" | "needs_resources" | "complete",
      "n_steps":          <int>   number of steps in the plan being executed,
      "n_outcomes":       <int>   number of steps that have finished (any verdict),
      "n_fulfilled":      <int>   number of finished steps judged fulfilled,
      "all_fulfilled":    <bool>  n_outcomes > 0 and every outcome fulfilled,
      "halted_at_step":   <int> | null   step_number of the FIRST unfulfilled step,
      "attempts":         <int> | null   engineer attempts on that step,
      "reason":           <str> | null   that step's outcome reason,
      "final_step_agent": <str> | null   agent of the plan's LAST step
                                         (Denario's report is written by a
                                         trailing "researcher" step),
      "flagged_steps":    [<int>, ...]   fulfilled steps whose report carries an
                                         advisory claim (numbers present in the
                                         run's outputs, attribution unconfirmed);
                                         additive — never changes `status`,
      "infeasible_steps": [<int>, ...]   steps completed with a requirement the step
                                         evaluator judged impossible in this
                                         environment and recorded as a substitution
                                         (`StepVerdict.infeasible_requirements`); the
                                         step's own outcome carries the list and the
                                         justification, and the step summary states
                                         what was not delivered. Additive — never
                                         changes `status`,
      "unverified_infeasible_steps":     the subset of those whose claim the engine
                        [<int>, ...]     could NOT check against the installed
                                         environment (no resolvable symbol named), so
                                         it rests on the evaluator's assertion alone.
                                         A verified absence is a fact and is NOT
                                         listed here; `max_unverified_infeasible_steps`
                                         caps how many of these one plan may pass on,
      "input_sourced_demotion_steps":    steps where a claim the deterministic grounding
                        [<int>, ...]     pass had charged as unsupported was demoted to
                                         advisory because a forced-choice classification,
                                         inside the envelope in `researcher/grounding.py`,
                                         called it a description of PROVIDED data rather
                                         than an asserted result. The step outcome and
                                         `logs/step_N_input_sourced_demotions.json` carry
                                         the quoted span and the justification. This is
                                         the only model judgement in the engine that can
                                         weaken a deterministic finding, so it is listed
                                         for audit. Additive — never changes `status`,
      "review_unavailable_steps":        present ONLY when it is not empty: the steps
                        [<int>, ...]     after which the independent review
                                         (`workflow/review.py`) was due and no model gave
                                         a verdict, so the work went on unreviewed. The
                                         step outcome carries `review_unavailable` and
                                         the reason. Additive — never changes `status`,
      "review_partial_steps":            present ONLY when it is not empty: the steps
                        [<int>, ...]     whose independent review answered "ok" without
                                         having seen everything: source files or part of
                                         the task text were left out of its prompt, or
                                         the reviewer named parts it needed and was not
                                         shown. The step outcome carries
                                         `review_partial`, `review_partial_code`,
                                         `review_omitted_code`, `review_task_cut`,
                                         `review_not_seen`, `review_partial_note` and,
                                         when texts under `not_seen` read like findings,
                                         `review_finding_candidates`.
                                         Additive — never changes `status`,
      "needs_resources":  present ONLY with status "needs_resources" (workflow layer):
                        {"step": <int>, "limit": "code_execution_timeout" | "memory" | "cores"
                                 | "engineer_loop_max_wall_s" | "engineer_loop_max_tokens"
                                 | "engineer_loop_max_tool_calls",
                         "current": <number>, "suggested": <number>,
                         "unit": "s" | "GB" | "cores" | "tokens" | "calls",
                         "evidence": <short text>}
                                         the budget the step needs raised, decided from
                                         the engine's records of the step's runs and
                                         loops (`deep_research/exhaustion.py`; the full
                                         record is `logs/step_N_exhaustion_K.json`),
      "redone_steps":     present ONLY when it is not empty (workflow layer): the steps
                        [{"step", "goal", "round", "of_step"}, ...]
                                         that redo a step which ran out of budget; the
                                         failed tries are in `logs/redo_history.json`.
                                         Additive — never changes `status`,
      "review_skipped":   present ONLY when it is not empty (workflow deadline): the review
                        [{"round", "after_step", "reason", "seconds_left", "seconds_needed"}]
                                         rounds the deadline left no time for, reason "workflow
                                         deadline". Additive — never changes `status`,
      "review_findings_unapplied": present ONLY when it is not empty (workflow deadline): the
                        [{"round", "after_step", "findings", "fix_estimate_s", "seconds_left"}]
                                         findings of a review made alone (only the call fitted
                                         before the deadline); no fix step ran, the step's answer
                                         stayed, and the status is "needs_resources" with reason
                                         "review findings, no time to fix",
      "deadline_clipped": present ONLY when it is not empty (workflow deadline): the budgets
                        [{"step", "attempt", "what", "clipped_budget_s", "own_budget_s"}]
                                         the deadline shortened ("loop wall budget" of an attempt,
                                         "executor timeout" of a run). Additive,
      "deadline":         present ONLY with a workflow deadline (`PlanContext.workflow_deadline`), with
      "workflow_deadline", "last_completed_step": whether the deadline was reached (bool), the
                                         value given (UNIX time) and the highest fulfilled step (None
                                         before one); once it was reached also
      "deadline_reached_at", "stopped_at_step", "deadline_stop": the UNIX time of the stop, the
                                         step cut short or not started, and the stop's record
                                         {"status": "deadline", "deadline", "stopped_at", "why",
                                         "completed_steps", "cut_step", "skipped",
                                         "review_rounds_done", "estimate_s", "estimate_parts"}.
                                         The status is then "needs_resources", `reason` the stop's reason,
                                         `halted_at_step` the first unfulfilled step (else
                                         `stopped_at_step`), and `needs_resources` the stop for
                                         resources: limit "workflow_deadline", reason "workflow
                                         deadline", `current` the seconds the deadline allowed,
                                         `suggested` those plus the estimate,
      "updated_at":       <ISO-8601 UTC timestamp>
    }

`status` is:
  * "complete"    ONLY when every step in the plan has an outcome AND every outcome
                  is fulfilled — the only state in which downstream may treat the
                  run's artifacts as a finished analysis;
  * "halted"      as soon as any step's outcome is unfulfilled. `halted_at_step` is
                  the FIRST unfulfilled step; with adaptive planning on, a step that
                  merely exhausted its attempt budget may be answered by rewriting the
                  remaining plan, so later steps can still have run after it (see
                  `deep_research.nodes._replannable_exhaustion`). The status stays
                  "halted" either way — the plan did not deliver every step, which is
                  the conservative signal a consumer needs. With the workflow layer on,
                  a step that ran out of budget is revised and run again instead
                  (`deep_research/exhaustion.py`): its failed try leaves the outcomes
                  (it is in `logs/redo_history.json`), so the run can still end
                  "complete" once every step's goal is fulfilled, and "halted" means a
                  goal was not reached after its revisions;
  * "needs_resources" when a step stopped because a budget is too small for it
                  (the workflow layer's rule, `deep_research/exhaustion.py`): the run
                  did not deliver, and the `needs_resources` object names the budget an
                  operator must raise before the analysis is run again. It is not a
                  failure to retry as it is. `halted_at_step`, `attempts` and `reason`
                  describe that step as for "halted". It is also the status of a stop at the workflow deadline
                  (`PlanContext.workflow_deadline`, `workflow/deadline.py`), with limit
                  "workflow_deadline", `deadline` true and the stop's record in `deadline_stop`;
  * "in_progress" otherwise — including a run that crashed or was killed mid-way,
                  since the file is only ever advanced by a checkpoint. A consumer
                  MUST treat anything other than "complete" as not done.

Adaptive planning can rewrite the not-yet-run tail, so `n_steps` reflects the plan
as of the latest checkpoint. The file is best-effort like the run summary: a
failed write is logged and never breaks the run.
"""

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from cmbagent_lg.planning.schemas import Plan

ANALYSIS_STATUS_FILENAME = "analysis_status.json"


def save_final_plan(plan: Plan, work_dir: str | Path) -> Path:
    """Write the final plan to `{work_dir}/planning/final_plan.json`. Returns the path."""
    out = Path(work_dir).expanduser() / "planning" / "final_plan.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(plan.model_dump_json(indent=2))
    return out


def load_final_plan(work_dir: str | Path) -> Plan:
    """Read the final plan back from `{work_dir}/planning/final_plan.json`.

    Inverse of `save_final_plan` — lets an out-of-process caller (e.g. the MCP
    server) execute or restart a previous plan without re-planning.
    """
    src = Path(work_dir).expanduser() / "planning" / "final_plan.json"
    if not src.is_file():
        raise FileNotFoundError(f"No saved plan at {src}")
    return Plan.model_validate_json(src.read_text())


def save_trace_id(trace_id: str, work_dir: str | Path) -> Path:
    """Write the langfuse trace ID to `{work_dir}/langfuse_trace_id.txt`.

    Consumed by `cmbagent-lg-cost <work_dir>`; the trace is also viewable at
    `{LANGFUSE_HOST}/project/<pid>/traces/<id>`.
    """
    out = Path(work_dir).expanduser() / "langfuse_trace_id.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(trace_id + "\n")
    return out


def default_work_dir() -> Path:
    """`./work_dir/{YYYY-mm-dd_HH-MM-SS}/` — cmbagent-style timestamped run dir."""
    return Path("work_dir") / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def save_deep_research_summary(
    work_dir: str | Path,
    plan: Plan,
    step_outcomes: list,
    step_summaries: list | None = None,
    data_pack: dict | None = None,
    deadline: dict | None = None,
) -> Path:
    """Write a deep_research run summary to `{work_dir}/logs/deep_research_run.json`.

    The plan that was executed plus each step's outcome, in one file, so a run
    can be inspected without grepping the per-step verdict files. `data_pack` (the run's data pack and its use,
    `datapack.run_record`) is written only when the run has one.
    """
    import json as _json
    out_dir = Path(work_dir).expanduser() / "logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "deep_research_run.json"
    out.write_text(
        _json.dumps(
            {
                "plan": plan.model_dump(),
                "n_steps": len(plan.sub_tasks),
                "outcomes": step_outcomes,
                "all_fulfilled": bool(
                    step_outcomes
                    and all(o.get("fulfilled") for o in step_outcomes)
                ),
                "step_summaries": step_summaries or [],
                **({"data_pack": data_pack} if data_pack is not None else {}),
                **deadline_lists(step_outcomes),
                # Only after a stop at the workflow deadline: "status": "deadline" and the stop's record.
                **({"status": "deadline", "deadline_stop": deadline} if deadline else {}),
            },
            indent=2,
        )
    )
    return out


def analysis_status(plan: Plan, step_outcomes: list, data_pack: Optional[dict] = None,
                    deadline: Optional[dict] = None, workflow_deadline: Optional[float] = None) -> dict:
    """The status record described in the module docstring, computed from the plan and
    the per-step outcomes (`{"step_number", "fulfilled", "attempts", "reason", ...}`).
    Pure; never raises on malformed outcomes (missing keys read as unfulfilled/None)."""
    outcomes = list(step_outcomes or [])
    sub_tasks = list(getattr(plan, "sub_tasks", None) or [])
    n_steps = len(sub_tasks)
    n_outcomes = len(outcomes)
    n_fulfilled = sum(1 for o in outcomes if isinstance(o, dict) and o.get("fulfilled"))
    halted: Optional[dict] = next(
        (o for o in outcomes if not (isinstance(o, dict) and o.get("fulfilled"))), None
    )
    all_fulfilled = n_outcomes > 0 and halted is None
    needs = next((o.get("needs_resources") for o in outcomes
                  if isinstance(o, dict) and not o.get("fulfilled") and o.get("needs_resources")), None)
    if deadline:
        # The analysis stopped at the workflow deadline (`workflow/deadline.py`): a stop for resources (limit
        # "workflow_deadline"), so a caller that reads status "needs_resources" stops on it as on any other; the
        # fields `deadline` (true) and `deadline_stop` (the stop's record) say it was the deadline.
        needs = deadline.get("needs_resources") or {"limit": "workflow_deadline", "reason": "workflow deadline"}
    if needs:
        status = "needs_resources"
    elif halted is not None:
        status = "halted"
    elif all_fulfilled and n_steps > 0 and n_outcomes >= n_steps:
        status = "complete"
    else:
        status = "in_progress"

    def _get(key):
        return halted.get(key) if isinstance(halted, dict) else None

    halted_step = _get("step_number")
    if halted is not None and halted_step is None:
        halted_step = outcomes.index(halted) + 1
    reason = _get("reason")
    if deadline:
        halted_step = halted_step if halted_step is not None else deadline.get("stopped_at_step")
        reason = deadline.get("why") or "workflow deadline"
    unreviewed = [o.get("step_number", i + 1) for i, o in enumerate(outcomes)
                  if isinstance(o, dict) and o.get("review_unavailable")]
    partly_reviewed = [o.get("step_number", i + 1) for i, o in enumerate(outcomes)
                       if isinstance(o, dict) and o.get("review_partial")]
    redone = [{"step": o.get("step_number", i + 1), "goal": o["redo_of"].get("goal"),
               "round": o["redo_of"].get("round"), "of_step": o["redo_of"].get("of_step")}
              for i, o in enumerate(outcomes) if isinstance(o, dict) and isinstance(o.get("redo_of"), dict)]
    return {
        "status": status,
        "n_steps": n_steps,
        "n_outcomes": n_outcomes,
        "n_fulfilled": n_fulfilled,
        "all_fulfilled": all_fulfilled,
        "halted_at_step": halted_step,
        "attempts": _get("attempts"),
        "reason": str(reason) if reason is not None else None,
        "final_step_agent": (
            getattr(sub_tasks[-1], "sub_task_agent", None) if sub_tasks else None
        ),
        "flagged_steps": [
            o.get("step_number", i + 1) for i, o in enumerate(outcomes)
            if isinstance(o, dict) and o.get("fulfilled") and o.get("advisory_claims")
        ],
        "infeasible_steps": [
            o.get("step_number", i + 1) for i, o in enumerate(outcomes)
            if isinstance(o, dict) and o.get("infeasible_requirements")
        ],
        "unverified_infeasible_steps": [
            o.get("step_number", i + 1) for i, o in enumerate(outcomes)
            if isinstance(o, dict) and o.get("infeasible_requirements")
            and o.get("infeasibility_status") != "verified_absent"
        ],
        "input_sourced_demotion_steps": [
            o.get("step_number", i + 1) for i, o in enumerate(outcomes)
            if isinstance(o, dict) and o.get("input_sourced_demotions")
        ],
        # Only when a review was due and unavailable: a run without the review writes the record of before.
        **({"review_unavailable_steps": unreviewed} if unreviewed else {}),
        # Only with a workflow deadline that skipped a review round or shortened a budget (`deadline_lists`).
        **deadline_lists(outcomes),
        # Only when a review answered "ok" on a prompt that did not show everything.
        **({"review_partial_steps": partly_reviewed} if partly_reviewed else {}),
        # Only with the workflow layer: the budget a step needs raised, and the steps that redo a failed one.
        **({"needs_resources": dict(needs)} if needs else {}),
        **({"redone_steps": redone} if redone else {}),
        # Only with a data pack (`PlanContext.data_pack`): its name, version, content hash and use.
        **({"data_pack": data_pack} if data_pack is not None else {}),
        # Only with a workflow deadline (`PlanContext.workflow_deadline`): whether it was reached, the value given,
        # the last completed step, and, once it was reached, when, where and the stop's record.
        **(_deadline_fields(outcomes, deadline, workflow_deadline)
           if deadline or workflow_deadline is not None else {}),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def deadline_lists(outcomes: list) -> dict:
    """What the workflow deadline cut back in a run, from the step outcomes, each list present only when not empty:
    `review_skipped` ([{"round", "after_step", "reason": "workflow deadline", "seconds_left", "seconds_needed"}], the
    review rounds the deadline left no time for), `review_findings_unapplied` ([{"round", "after_step", "findings",
    "fix_estimate_s", "seconds_left"}], the findings of a review made alone at the deadline, with the estimate of the
    fix step they would have needed) and `deadline_clipped` ([{"step", "attempt", "what" ("loop wall
    budget" or "executor timeout"), "clipped_budget_s", "own_budget_s"}], the budgets it shortened)."""
    skipped, clipped, unapplied = [], [], []
    for o in outcomes or []:
        if isinstance(o, dict):
            skipped += [dict(x) for x in o.get("review_skipped") or []]
            clipped += [dict(x) for x in o.get("deadline_clipped") or []]
            unapplied += [dict(x) for x in o.get("review_findings_unapplied") or []]
    return {**({"review_skipped": skipped} if skipped else {}), **({"deadline_clipped": clipped} if clipped else {}),
            **({"review_findings_unapplied": unapplied} if unapplied else {})}


def _deadline_fields(outcomes: list, deadline: Optional[dict], workflow_deadline: Optional[float]) -> dict:
    """The status fields of a run with a workflow deadline: `deadline` (reached or not), `workflow_deadline` (the value
    given), `last_completed_step` (the highest fulfilled step, None before one), and, once reached,
    `deadline_reached_at` (UNIX time), `stopped_at_step` and `deadline_stop` (the stop's record)."""
    done = [o.get("step_number", i + 1) for i, o in enumerate(outcomes) if isinstance(o, dict) and o.get("fulfilled")]
    out = {"deadline": bool(deadline),
           "workflow_deadline": workflow_deadline if workflow_deadline is not None
           else (deadline or {}).get("deadline"),
           "last_completed_step": max(done) if done else None}
    if deadline:
        out.update(deadline_reached_at=deadline.get("stopped_at"), stopped_at_step=deadline.get("stopped_at_step"),
                   deadline_stop={k: v for k, v in deadline.items() if k != "needs_resources"})
    return out


def save_analysis_status(work_dir: str | Path, plan: Plan, step_outcomes: list,
                         data_pack: Optional[dict] = None, deadline: Optional[dict] = None,
                         workflow_deadline: Optional[float] = None) -> Path:
    """Write `{work_dir}/logs/analysis_status.json` (see the module docstring for the
    contract). Written atomically (tmp + rename) so a reader never sees a torn file."""
    out_dir = Path(work_dir).expanduser() / "logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / ANALYSIS_STATUS_FILENAME
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(analysis_status(plan, step_outcomes, data_pack, deadline, workflow_deadline), indent=2))
    tmp.replace(out)
    return out


def load_analysis_status(work_dir: str | Path) -> Optional[dict]:
    """Read the status record back, or None when absent/unreadable (an older run)."""
    src = Path(work_dir).expanduser() / "logs" / ANALYSIS_STATUS_FILENAME
    try:
        return json.loads(src.read_text())
    except Exception:  # noqa: BLE001 — absent or torn file reads as "unknown"
        return None


def prepare_work_dir(work_dir: str | Path, clear: bool = True) -> Path:
    """Resolve, optionally wipe, and (re)create a work_dir. Returns the Path.

    `clear=True` (default) empties it first: rerunning into an existing work_dir
    otherwise leaves stale artifacts (e.g. `codebase/step_2.py` from a longer
    previous run) that make the directory misleading.
    """
    wd = Path(work_dir).expanduser()
    if clear and wd.exists():
        shutil.rmtree(wd)
    wd.mkdir(parents=True, exist_ok=True)
    return wd
