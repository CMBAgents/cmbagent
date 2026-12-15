"""The workflow deadline (`PlanContext.workflow_deadline`): one clock for the whole analysis.

A step's budgets bound that step, but redos, replans, review-inserted fix steps and executor reruns each get budgets
of their own, so nothing bounded the total: in a benchmark round all four runs of one long case were killed by the
runner's 8 h cap and scored 0, one of them holding a solved answer (step 1 used 27,000 s of loop time, then 1,800 s
of executor reruns, then two review rounds of fix steps). With a deadline every decision checks one clock first:

    remaining = deadline - now - deadline_closing_reserve_s        (time left for work; the reserve writes records)

- A step, a loop or one-shot attempt, a redo or a replan starts only when `remaining` covers a useful attempt
  (`deadline_min_attempt_s`) plus the expected final run of the step's script (`final_run_reserve`). A loop
  attempt's wall budget is at most `remaining` less that reserve.
- An executor run's timeout is at most `remaining`.
- A review round starts only when `remaining` covers the review call, a minimal fix step and an executor run;
  otherwise the round is recorded as skipped ("workflow deadline").
- Steps share the time: a step runs under its own deadline, `remaining` less `deadline_min_step_reserve_s` for each
  step after it, so a step cannot take the time of the steps that follow; time a step leaves unused is the next
  step's, since `remaining` is read again for each.
- At the deadline the analysis stops cleanly (`nodes.deadline_stop`): the outputs of the completed steps stay; a step
  cut short keeps its outputs only when its last run of its script exited 0, else it is rolled back to the backup
  taken before it; the run ends with a stop for resources, limit "workflow_deadline", and an estimate of the time it
  would have needed (the step and review budgets left unspent).

With `workflow_deadline` None nothing here is called: every prompt, budget, record and behaviour is that of before.
The clock is `now()`, which tests replace.
"""

from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path
from typing import Optional

DEFAULT_CLOSING_RESERVE_S = 120.0
DEFAULT_MIN_ATTEMPT_S = 900.0
DEFAULT_MIN_STEP_RESERVE_S = 600.0
DEFAULT_REVIEW_CALL_S = 600.0
_HEADER = re.compile(r"# returncode=(-?\d+) timed_out=(True|False) elapsed=([\d.]+)s")


def now() -> float:
    """The clock every deadline decision reads (tests replace it)."""
    return time.time()


def on(ctx) -> bool:
    """A deadline is set."""
    return getattr(ctx, "workflow_deadline", None) is not None


def _setting(ctx, name: str, default: float) -> float:
    v = getattr(ctx, name, None)
    return float(default if v is None else v)


def closing_reserve(ctx) -> float:
    return _setting(ctx, "deadline_closing_reserve_s", DEFAULT_CLOSING_RESERVE_S)


def min_attempt(ctx) -> float:
    return _setting(ctx, "deadline_min_attempt_s", DEFAULT_MIN_ATTEMPT_S)


def min_step_reserve(ctx) -> float:
    return _setting(ctx, "deadline_min_step_reserve_s", DEFAULT_MIN_STEP_RESERVE_S)


def remaining(ctx) -> float:
    """Seconds left for work: the deadline less now less the closing reserve (math.inf without a deadline)."""
    if not on(ctx):
        return math.inf
    return float(ctx.workflow_deadline) - now() - closing_reserve(ctx)


# ── the expected final run of a step's script ────────────────────────────


def last_run_s(work_dir, n: int) -> float:
    """The longest of the latest recorded runs of step `n`'s script: the executor's (`codebase/step_N.log`) and the
    loop's final run (`logs/step_N_final_run.json`). 0 without one."""
    if not work_dir:
        return 0.0
    wd = Path(work_dir)
    out = 0.0
    try:
        m = _HEADER.search((wd / "codebase" / f"step_{n}.log").read_text(errors="replace")[:300])
        if m:
            out = max(out, float(m.group(3)))
    except OSError:
        pass
    try:
        rec = json.loads((wd / "logs" / f"step_{n}_final_run.json").read_text())
        out = max(out, float(rec.get("wall_s") or 0.0))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return out


def final_run_reserve(ctx, step=None, work_dir=None, n: Optional[int] = None) -> float:
    """Seconds kept for the run of the step's script that follows an attempt: as the loop's own reserve
    (`loop_engineer.Toolbox.final_run_reserve`), 1.25 times the last run plus a minute, at least a tenth of the loop's
    wall budget plus a minute, at most the step's execution timeout plus a minute."""
    from cmbagent_lg.context import effective_code_execution_timeout

    expected = last_run_s(work_dir, n) if n is not None else 0.0
    wall = float(getattr(ctx, "engineer_loop_max_wall_s", 0) or 0)
    want = max(1.25 * expected, 0.1 * wall) + 60.0
    return min(want, float(effective_code_execution_timeout(ctx, step)) + 60.0)


def can_start(ctx, step=None, work_dir=None, n: Optional[int] = None) -> tuple:
    """(True, "") when `remaining` covers a useful attempt plus the final run's reserve; else (False, why)."""
    if not on(ctx):
        return True, ""
    left = remaining(ctx)
    need = min_attempt(ctx) + final_run_reserve(ctx, step, work_dir, n)
    if left >= need:
        return True, ""
    return False, (f"workflow deadline: {max(left, 0):.0f} s left before the deadline's closing reserve, less than "
                   f"the {need:.0f} s a useful attempt and its final run need")


def attempt_wall(ctx, wall: float, step=None, work_dir=None, n: Optional[int] = None) -> float:
    """A loop attempt's wall budget: `wall`, at most `remaining` less the final run's reserve."""
    if not on(ctx):
        return wall
    return max(1.0, min(float(wall), remaining(ctx) - final_run_reserve(ctx, step, work_dir, n)))


def run_timeout(ctx, timeout: float) -> int:
    """An executor run's timeout: `timeout`, at most `remaining` (at least 1 s)."""
    if not on(ctx):
        return timeout
    return int(max(1, min(float(timeout), math.floor(remaining(ctx)))))


def step_deadline(ctx, steps_after: int, step=None, work_dir=None, n: Optional[int] = None) -> float:
    """The deadline a step runs under: the time left less `deadline_min_step_reserve_s` for each of the
    `steps_after` steps after it, but never less than a useful attempt and its final run when the time left allows
    them (an absolute time, closing reserve included, as `workflow_deadline`)."""
    left = remaining(ctx)
    share = left - max(0, int(steps_after)) * min_step_reserve(ctx)
    floor = min(left, min_attempt(ctx) + final_run_reserve(ctx, step, work_dir, n))
    return float(ctx.workflow_deadline) - left + max(share, floor)


def step_context(ctx, steps_after: int, step=None, work_dir=None, n: Optional[int] = None):
    """`ctx` with the step's own deadline (`step_deadline`); `ctx` itself without a deadline."""
    if not on(ctx):
        return ctx
    import dataclasses

    d = step_deadline(ctx, steps_after, step, work_dir, n)
    return dataclasses.replace(ctx, workflow_deadline=min(float(ctx.workflow_deadline), d))


def review_call_s(ctx) -> float:
    """Seconds one review call may take (`review_call_timeout_s`, else `DEFAULT_REVIEW_CALL_S`)."""
    return float(getattr(ctx, "review_call_timeout_s", None) or DEFAULT_REVIEW_CALL_S)


def review_samples(ctx) -> int:
    """The independent reviews one round makes (`review_samples`, at least 1). They are made one after another
    (`review._review_round`), so a round's calls take up to this many times `review_call_s`."""
    return max(1, int(getattr(ctx, "review_samples", 1) or 1))


def review_mode(ctx, work_dir=None, n: Optional[int] = None, step=None) -> tuple:
    """("full" | "review_only" | "skip", seconds left, seconds a full round needs, samples to make). The samples are
    made one after another, so each costs a review call:
    - "full": a fix step and a run of the script fit after at least one sample; the samples made are as many as fit
      with them (all of `review_samples` when the whole round fits, `review_need`);
    - "review_only": no fix step fits, but at least one sample does: as many samples as fit are made, and a round
      with findings cannot fix them;
    - "skip": not even one sample fits.
    Fewer samples than `review_samples` are recorded by the round. Always "full" with every sample without a
    deadline."""
    samples = review_samples(ctx)
    if not on(ctx):
        return "full", math.inf, 0.0, samples
    left, need = review_need(ctx, work_dir, n, step)
    call = review_call_s(ctx)
    fix = need - samples * call                     # a minimal fix step and a run of the script
    with_fix = int(math.floor((left - fix) / call)) if left >= fix else 0
    if with_fix >= 1:
        return "full", left, need, min(samples, with_fix)
    alone = int(math.floor(left / call))
    if alone >= 1:
        return "review_only", left, need, min(samples, alone)
    return "skip", left, need, 0


def review_need(ctx, work_dir=None, n: Optional[int] = None, step=None) -> tuple:
    """(seconds left, seconds a whole review round needs): its calls, one per sample (`review_samples` times
    `review_call_timeout_s`), a minimal fix step (`deadline_min_attempt_s`) and an executor run of the reviewed
    step's script (`final_run_reserve`)."""
    return remaining(ctx), (review_samples(ctx) * review_call_s(ctx) + min_attempt(ctx)
                            + final_run_reserve(ctx, step, work_dir, n))


def review_fits(ctx, work_dir=None, n: Optional[int] = None, step=None) -> tuple:
    """(True, "") when `remaining` covers a whole review round, every sample included (`review_need`); else (False,
    why)."""
    if not on(ctx):
        return True, ""
    left, need = review_need(ctx, work_dir, n, step)
    if left >= need:
        return True, ""
    return False, (f"workflow deadline: {max(left, 0):.0f} s left, less than the {need:.0f} s a review round needs "
                   f"(the review call, a minimal fix step and a run of the script)")


# ── copies of a step's clean runs ─────────────────────────────────────────
#
# A step the deadline cuts short is put back to the outputs of its latest clean run when it had one: a benchmark step
# whose first attempt had delivered a correct answer (its run exited 0; the evaluator rejected it on other grounds)
# was rolled back to before the step at the deadline, which deleted that answer.

_POST_RUN = re.compile(r"^post_run_(\d+)_(\d+)$")


def keep_clean_run(work_dir, n: int, attempt: int) -> dict:
    """After a clean run of step `n`'s script (exit 0, not timed out) in attempt `attempt`, by the loop or by the
    executor: copy the step's outputs to `logs/post_run_N_A/` (`review.backup_outputs`, with its size limit) and remove
    the step's older copies. {"files": k, "name"} or {"skipped": why}."""
    from cmbagent_lg.workflow.review import backup_outputs

    if not work_dir:
        return {"skipped": "no run directory"}
    name = f"post_run_{int(n)}_{int(attempt)}"
    res = backup_outputs(work_dir, name)
    if "skipped" in res:
        return res
    for old in clean_runs(work_dir, n):
        if old != name:
            import shutil

            shutil.rmtree(Path(work_dir) / "logs" / old, ignore_errors=True)
    return {**res, "name": name}


def clean_runs(work_dir, n: int) -> list:
    """Step `n`'s clean-run copies (`post_run_N_A`), oldest first by the time they were taken."""
    logs = Path(work_dir) / "logs" if work_dir else None
    if logs is None or not logs.is_dir():
        return []
    found = []
    for d in logs.iterdir():
        m = _POST_RUN.match(d.name)
        if m and int(m.group(1)) == int(n) and (d / "list.json").is_file():
            found.append(((d / "list.json").stat().st_mtime_ns, int(m.group(2)), d.name))
    return [name for _, _, name in sorted(found)]


def forget_clean_runs(work_dir, n: int) -> None:
    """Remove step `n`'s clean-run copies (a new step starts under that number)."""
    import shutil

    for name in clean_runs(work_dir, n):
        shutil.rmtree(Path(work_dir) / "logs" / name, ignore_errors=True)


# ── the stop ─────────────────────────────────────────────────────────────


def last_run_ok(work_dir, n: int) -> Optional[bool]:
    """Whether the latest recorded run of step `n`'s script (the executor's or the loop's final run, whichever ended
    last) exited 0 without timing out; None when there is none."""
    if not work_dir:
        return None
    wd = Path(work_dir)
    runs = []
    log = wd / "codebase" / f"step_{n}.log"
    try:
        m = _HEADER.search(log.read_text(errors="replace")[:300])
        if m:
            runs.append((log.stat().st_mtime, int(m.group(1)) == 0 and m.group(2) == "False"))
    except OSError:
        pass
    rec_p = wd / "logs" / f"step_{n}_final_run.json"
    try:
        rec = json.loads(rec_p.read_text())
        runs.append((rec_p.stat().st_mtime, rec.get("returncode") == 0 and not rec.get("timed_out")))
    except (OSError, ValueError, AttributeError):
        pass
    if not runs:
        return None
    return sorted(runs)[-1][1]


def step_budget_s(ctx, plan, step) -> float:
    """The wall time a step may use by its own budgets: a loop step its loops' share (`engineer_loop_step_factor`
    times one attempt's wall budget), any other step its attempts times its execution timeout."""
    from cmbagent_lg.context import effective_code_execution_timeout
    from cmbagent_lg.workflow.budgets import step_context as budget_context

    sctx = budget_context(ctx, plan, step)
    if getattr(step, "sub_task_agent", None) != "engineer":
        return min_attempt(sctx)
    if getattr(sctx, "engineer_mode", "one_shot") == "loop":
        factor = float(getattr(sctx, "engineer_loop_step_factor", 3.0) or 3.0)
        return factor * float(sctx.engineer_loop_max_wall_s) + float(effective_code_execution_timeout(sctx, step))
    return float(getattr(sctx, "max_n_attempts", 3)) * float(effective_code_execution_timeout(sctx, step))


def fix_step_budget_s(ctx, plan) -> float:
    """The wall time a step that fixes a review's findings may use by its own (capped) budgets."""
    from cmbagent_lg.planning.schemas import Step

    return step_budget_s(ctx, plan, Step(sub_task="fix", sub_task_agent="engineer", bullet_points=[], kind="review"))


def stop_record(ctx, state: dict, why: str, started_at: Optional[float]) -> dict:
    """The record of a stop at the workflow deadline: the steps completed, the step cut short (kept or rolled back),
    what was skipped, the reviews done, and the estimate of the time the analysis would have needed (the unspent
    budgets of the step cut short and of the steps not started, and the review rounds not made), with the
    `needs_resources` object the caller's stop for resources reads (limit "workflow_deadline")."""
    from cmbagent_lg.workflow import review_on

    plan = state["plan"]
    outcomes = list(state.get("step_outcomes") or [])
    done = [o.get("step_number") for o in outcomes if isinstance(o, dict) and o.get("fulfilled")]
    cut = next((o for o in reversed(outcomes) if isinstance(o, dict) and o.get("deadline_cut")), None)
    n_done = len(outcomes)
    tasks = list(plan.sub_tasks)
    estimate, parts = 0.0, []
    if cut is not None:
        k = int(cut.get("step_number") or n_done)
        left = max(0.0, step_budget_s(ctx, plan, tasks[k - 1]) - float(cut.get("wall_s") or 0.0)) \
            if 1 <= k <= len(tasks) else 0.0
        estimate += left
        parts.append({"step": k, "unspent_s": round(left)})
    for i, st in enumerate(tasks[n_done:], start=n_done + 1):
        b = step_budget_s(ctx, plan, st)
        estimate += b
        parts.append({"step": i, "budget_s": round(b)})
    rounds = int(getattr(ctx, "review_rounds", 2))
    done_rounds = int(state.get("review_rounds_done", 0) or 0)
    if review_on(ctx) and done_rounds < rounds and any(s.sub_task_agent == "engineer" for s in tasks):
        from cmbagent_lg.workflow.budgets import REVIEW_STEP_CAP

        per = review_samples(ctx) * review_call_s(ctx) + float(REVIEW_STEP_CAP["engineer_loop_max_wall_s"])
        estimate += (rounds - done_rounds) * per
        parts.append({"review_rounds": rounds - done_rounds, "per_round_s": round(per)})
    unapplied = state.get("deadline_review_unapplied") or None
    if unapplied:
        # The review found something and no fix step could run: its budget is part of what was needed.
        fix = float(unapplied.get("fix_estimate_s") or fix_step_budget_s(ctx, plan))
        estimate += fix
        parts.insert(0, {"review_fix_step": unapplied.get("round"), "budget_s": round(fix)})
    window = float(ctx.workflow_deadline) - float(started_at) if started_at else None
    step_at = int(cut.get("step_number")) if cut is not None else n_done + 1
    needs = {"step": step_at, "limit": "workflow_deadline", "current": round(window) if window else None,
             "suggested": round(window + estimate) if window else round(estimate), "unit": "s",
             "reason": "review findings, no time to fix" if unapplied else "workflow deadline",
             "evidence": (f"stopped at the workflow deadline ({why}); {len(done)} of {len(tasks)} step(s) completed; "
                          f"the step and review budgets left unspent come to about {estimate:.0f} s")}
    return {"status": "deadline", "deadline": float(ctx.workflow_deadline), "stopped_at": round(now(), 1),
            "stopped_at_step": step_at, "why": why, "completed_steps": done, "cut_step": dict(cut.get("deadline_cut") or {},
                                                                  step=cut.get("step_number")) if cut else None,
            "skipped": list(state.get("deadline_events") or []), "review_rounds_done": done_rounds,
            "estimate_s": round(estimate), "estimate_parts": parts, "needs_resources": needs}
