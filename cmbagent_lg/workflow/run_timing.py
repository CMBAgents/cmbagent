"""Where a run's time goes: `logs/timing.json`, cumulative, rewritten after every timed phase.

Written only when the workflow layer is on (`workflow.layer_on`); a default run writes nothing. Sources:
- every graph node decorated with `timing.timed_node` (`node_done`), grouped into phases by `NODE_PHASE`;
- the router's call (`route_workflow`) and each round of the independent review (`independent_review`);
- each loop of the loop engineer (`loop_done`): its wall time, the time spent waiting for the model (compaction and
  the closing account included), the part of it spent compacting (with the number of compactions and the summary
  calls' tokens), the time spent in tool calls (summed over calls; parallel calls overlap), and the time of the final
  runs the loop made itself.

The router and the planner run before the run directory is known: their times are held in this process under the run's
context object (`PlanContext`, by identity: two equal contexts are two runs) and written when the deep-research run of
that same object starts (`claim`), so they reach the file only when planning and execution run in one process, and
never another run's file. A context that is never executed drops its entry when it is garbage-collected.

Layout:
    {"updated": ..., "total_s": <sum of the phases>,
     "phases": {"router": {"s", "n"}, "planning": ..., "engineer": ..., "checks": ..., "executor": {"s", "n",
                "reused", "reused_script_s"}, "evaluators": ..., "replanning": ..., "review": ..., "other": ...},
     "steps": {"<N>": {"wall_s": <the step's whole run>, "phases": {...as above...},
                       "loops": [{"attempt", "wall_s", "model_s", "tool_s", "final_run_s", "compaction_s",
                                  "compactions", "compactions_deferred", "compactions_failed", "history_dropped",
                                  "compaction_tokens", "model_calls", "tool_calls", "tokens", "stop",
                                  "final_run_state"}],
                       "executor_runs": [{"attempt", "s", "script_s", "reused"}]}},
     "review_rounds": [{"round", "s", "findings_step_inserted", "review_unavailable" (only when true),
                        "review_partial" (only when true)}]}
"""

from __future__ import annotations

import json
import os
import threading
import time
import weakref
from pathlib import Path
from typing import Optional

NODE_PHASE = {
    "route_workflow": "router",
    "planner": "planning", "plan_reviewer": "planning", "format_plan": "planning", "format_review": "planning",
    "engineer": "engineer", "escalation": "engineer", "data_fixer": "engineer",
    "format_engineer": "checks", "static_preflight": "checks", "api_preflight": "checks", "preflight": "checks",
    "output_postcondition": "checks", "missing_input": "checks",
    "executor": "executor",
    "execution_evaluator": "evaluators", "step_evaluator": "evaluators", "image_reviewer": "evaluators",
    "adaptive_review": "replanning", "replan_tail": "replanning", "format_tail": "replanning",
    "merge_plan": "replanning",
    "independent_review": "review",
}
_STEP_NODE = "run_step"          # the whole of one step: its wall time, not a phase of its own

_LOCK = threading.Lock()
_PENDING: list = []              # [weak reference to the run's context, {phase: [seconds, count]}], before the run
                                 # directory is known


def _pending_for(ctx, create: bool) -> Optional[dict]:
    """The pending phases of `ctx`'s run (the same context object); dead entries are dropped."""
    _PENDING[:] = [e for e in _PENDING if e[0]() is not None]
    for ref, phases in _PENDING:
        if ref() is ctx:
            return phases
    if not create:
        return None
    phases: dict = {}
    _PENDING.append([weakref.ref(ctx), phases])
    return phases


def _on(ctx) -> bool:
    try:
        from cmbagent_lg.workflow import layer_on

        return ctx is not None and layer_on(ctx)
    except Exception:  # noqa: BLE001
        return False


def _path(work_dir) -> Optional[Path]:
    if not work_dir:
        return None
    return Path(work_dir).expanduser() / "logs" / "timing.json"


def _load(p: Path) -> dict:
    try:
        d = json.loads(p.read_text())
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def _bump(phases: dict, phase: str, s: float, **extra) -> None:
    e = phases.setdefault(phase, {"s": 0.0, "n": 0})
    e["s"] = round(e["s"] + float(s), 3)
    e["n"] += 1
    for k, v in extra.items():
        e[k] = round(e.get(k, 0) + v, 3) if isinstance(v, float) else e.get(k, 0) + v


def _update(work_dir, fn) -> None:
    """Apply `fn(record)` to `logs/timing.json` under the lock, with any pending phases folded in first."""
    p = _path(work_dir)
    if p is None:
        return
    with _LOCK:
        rec = _load(p)
        rec.setdefault("phases", {})
        rec.setdefault("steps", {})
        rec.setdefault("review_rounds", [])
        fn(rec)
        rec["total_s"] = round(sum(v.get("s", 0.0) for v in rec["phases"].values()), 3)
        rec["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(rec, indent=1))
            os.replace(tmp, p)
        except OSError:
            pass


def add(ctx, work_dir, phase: str, seconds: float, step: Optional[int] = None) -> None:
    """Add `seconds` to `phase` (and to the step's own phases when `step` is given). Never raises."""
    if not _on(ctx):
        return
    try:
        if not work_dir:
            with _LOCK:
                e = _pending_for(ctx, create=True).setdefault(phase, [0.0, 0])
                e[0] += float(seconds)
                e[1] += 1
            return

        def fn(rec):
            _bump(rec["phases"], phase, seconds)
            if step is not None:
                _bump(rec["steps"].setdefault(str(step), {}).setdefault("phases", {}), phase, seconds)

        _update(work_dir, fn)
    except Exception:  # noqa: BLE001 - timing is a record, never a cause of failure
        pass


def claim(ctx, work_dir) -> None:
    """Write the phases `ctx`'s run timed before its run directory was known (router, planning) into that run's
    `logs/timing.json`, and forget them. Never raises."""
    if not _on(ctx) or not work_dir:
        return
    try:
        with _LOCK:
            phases = _pending_for(ctx, create=False)
            _PENDING[:] = [e for e in _PENDING if e[1] is not phases]
        if not phases:
            return

        def fn(rec):
            for phase, (sec, n) in phases.items():
                e = rec["phases"].setdefault(phase, {"s": 0.0, "n": 0})
                e["s"] = round(e["s"] + sec, 3)
                e["n"] += n

        _update(work_dir, fn)
    except Exception:  # noqa: BLE001
        pass


def node_done(name: str, elapsed: float, args: tuple, result, kwargs: Optional[dict] = None) -> None:
    """Called by `timed_node` after every node, with the node's arguments: the state, and the runtime (passed by
    keyword by the graph, by position in direct calls). Never raises."""
    try:
        kwargs = kwargs or {}
        state = args[0] if args and isinstance(args[0], dict) else (kwargs.get("state") or {})
        runtime = args[1] if len(args) > 1 else kwargs.get("runtime")
        ctx = getattr(runtime, "context", None)
        if not _on(ctx):
            return
        work_dir = state.get("work_dir")
        if name == _STEP_NODE:
            n = state.get("step_index", 1)

            def fn(rec):
                st = rec["steps"].setdefault(str(n), {})
                st["wall_s"] = round(st.get("wall_s", 0.0) + elapsed, 3)

            _update(work_dir, fn)
            return
        phase = NODE_PHASE.get(name, "other")
        step = state.get("step_number") if "step_number" in state else None
        if name != "executor" or not isinstance(result, dict):
            add(ctx, work_dir, phase, elapsed, step)
            return
        reused = bool(result.get("execution_reused"))
        script_s = float(result.get("execution_elapsed_s") or 0.0)

        def fn(rec):
            extra = {"reused": 1, "reused_script_s": script_s} if reused else {}
            _bump(rec["phases"], "executor", elapsed, **extra)
            if step is not None:
                st = rec["steps"].setdefault(str(step), {})
                _bump(st.setdefault("phases", {}), "executor", elapsed, **extra)
                st.setdefault("executor_runs", []).append(
                    {"attempt": state.get("attempts"), "s": round(elapsed, 3), "script_s": round(script_s, 3),
                     "reused": reused})

        _update(work_dir, fn)
    except Exception:  # noqa: BLE001
        pass


def loop_done(ctx, work_dir, step: int, attempt: int, res: dict) -> None:
    """One loop of the loop engineer, from `run_loop`'s result. Never raises."""
    if not _on(ctx) or not work_dir:
        return
    try:
        entry = {"attempt": attempt}
        for k in ("wall_s", "model_s", "tool_s", "final_run_s", "compaction_s", "compactions",
                  "compactions_deferred", "compactions_failed", "history_dropped", "compaction_tokens",
                  "model_calls", "tool_calls", "tokens", "stop", "final_run_state", "token_split",
                  "budget_tokens", "summary_calls", "compaction_trigger", "compact_at_tokens"):
            entry[k] = res.get(k)
        # The summary calls' own record, from a loop that has one (`loop_engineer.run_loop`).
        for k in ("summary_model", "summary_retries", "summary_output_cuts", "summary_fallbacks",
                  "summary_token_split"):
            if k in res:
                entry[k] = res[k]

        def fn(rec):
            rec["steps"].setdefault(str(step), {}).setdefault("loops", []).append(entry)

        _update(work_dir, fn)
    except Exception:  # noqa: BLE001
        pass


def review_done(ctx, work_dir, seconds: float, result) -> None:
    """One pass of the independent review node that did something (a round, or the restore after a failed check
    step). Never raises."""
    if not _on(ctx) or not work_dir or not result:
        return
    try:
        def fn(rec):
            _bump(rec["phases"], "review", seconds)
            entry = {"round": result.get("review_rounds_done"), "s": round(seconds, 3),
                     "findings_step_inserted": bool(result.get("review_inserted"))}
            if result.get("review_unavailable"):       # the round ended without a verdict from any model
                entry["review_unavailable"] = True
            if result.get("review_partial"):           # an "ok" from a review that had not seen everything
                entry["review_partial"] = True
            rec["review_rounds"].append(entry)

        _update(work_dir, fn)
    except Exception:  # noqa: BLE001
        pass
