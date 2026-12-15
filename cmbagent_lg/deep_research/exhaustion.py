"""What the engine does with a step that ran out of budget, when the workflow layer is on (`workflow.layer_on`).

The rule:

A. The step is redone: the replanner revises THAT step (the same goal, in smaller steps or a simpler approach,
   `nodes.redo_step`) and it runs again; the later steps of the plan are kept. At most `max_step_redos` revisions of
   one step's goal. The analysis is complete only when every step's goal is fulfilled: a redone step's failed try is
   kept in `logs/redo_history.json`, never counted as done, never skipped.
B. When the evidence says the budget cannot fit what the step needs, the analysis stops with the terminal status
   `needs_resources` (`persistence.analysis_status`), naming the budget to raise:

       {"step": N, "limit": "code_execution_timeout" | "memory" | "cores" | "engineer_loop_max_wall_s"
                            | "engineer_loop_max_tokens" | "engineer_loop_max_tool_calls",
        "current": value, "suggested": value, "unit": "s" | "GB" | "tokens" | "calls", "evidence": short text}

   Decided from what the engine recorded, never from the model's opinion (`decide`), in this order:
     1. runs of the step's script hit the step's execution timeout at least twice (`code_execution_timeout`);
     2. runs of the step's script were killed without a traceback (exit -9 / 137, or an out-of-memory message) at
        least twice (`memory`);
     3. a loop ended on its wall budget having spent at least 60 % of it running commands rather than in model
        turns (`engineer_loop_max_wall_s`);
     4. the step's goal was redone `max_step_redos` times and every try made real progress (the step's script run,
        files written) without going in circles (repeated reads, compaction storms, repeated-call refusals, no run):
        the budget that ended the last try's loops (wall time, tokens or tool calls).
   A loop that goes in circles is not a resource problem: it is redone (A), and halts when the redos are spent.
   `cores` belongs to the contract for callers and planners; no record the engine keeps tells a core limit apart
   from a time limit, so the engine never names it itself.

Each decision and its evidence is written to `logs/step_N_exhaustion_K.json`. Without the layer nothing here runs:
a step that ran out of budget is handled as before (`nodes._replannable_exhaustion`).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

# "workflow_deadline" is set by the stop at the workflow deadline (`workflow/deadline.py`), never by `decide`.
RESOURCE_LIMITS = ("code_execution_timeout", "memory", "cores", "engineer_loop_max_wall_s", "engineer_loop_max_tokens",
                   "engineer_loop_max_tool_calls", "workflow_deadline")
UNITS = {"code_execution_timeout": "s", "memory": "GB", "cores": "cores", "engineer_loop_max_wall_s": "s",
         "engineer_loop_max_tokens": "tokens", "engineer_loop_max_tool_calls": "calls", "workflow_deadline": "s"}
DEFAULT_MAX_STEP_REDOS = 2
_REPEATS = 2                      # timeouts or kills that make a pattern
_EXEC_SHARE = 0.6                 # share of a loop's wall budget spent running commands that makes it a time problem
_COMPACTION_STORM = 0.12          # compactions per model call (at least 5) that make a loop go in circles
_REREADS = 3                      # re-read notes that make a loop go in circles
_OOM_TEXT = re.compile(r"out of memory|oom-kill|cannot allocate memory|MemoryError|Killed\b", re.I)
_HEADER = re.compile(r"# returncode=(-?\d+) timed_out=(True|False) elapsed=([\d.]+)s")


def max_step_redos(ctx) -> int:
    v = getattr(ctx, "max_step_redos", None)
    return DEFAULT_MAX_STEP_REDOS if v is None else max(0, int(v))


def redo_on(ctx) -> bool:
    """Rule A applies: the workflow layer is on and adaptive planning is not turned off."""
    from cmbagent_lg.workflow import layer_on

    return layer_on(ctx) and bool(getattr(ctx, "adaptive_planning", True))


# ── evidence ─────────────────────────────────────────────────────────────


def _executor_runs(work_dir: Path, n: int, timeout: int) -> list:
    """The executor's runs of step `n`'s script, from its run logs (`codebase/step_N.log` and the demoted
    `step_N_failure_K.log`, `step_N_bypassed_K.log`)."""
    runs = []
    cb = work_dir / "codebase"
    paths = [cb / f"step_{n}.log"] + sorted(cb.glob(f"step_{n}_failure_*.log")) + sorted(cb.glob(f"step_{n}_bypassed_*.log"))
    for p in paths:
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        m = _HEADER.search(text[:300])
        if not m:
            continue
        err = text.split("--- stderr ---", 1)[1] if "--- stderr ---" in text else ""
        runs.append({"by": "executor", "rc": int(m.group(1)), "timed_out": m.group(2) == "True",
                     "wall_s": float(m.group(3)), "timeout_s": timeout,
                     "traceback": "Traceback (most recent call last)" in err, "oom_text": bool(_OOM_TEXT.search(err))})
    return runs


def _loop_records(logs: Path, n: int) -> list:
    """The end record of each loop of step `n` (`logs/step_N_loop_attempt_K.jsonl`), oldest first."""
    out = []
    for p in sorted(logs.glob(f"step_{n}_loop_attempt_*.jsonl"),
                    key=lambda q: int(re.search(r"attempt_(\d+)", q.name).group(1))):
        end = None
        try:
            for line in p.read_text(errors="replace").splitlines():
                if '"kind": "end"' in line:
                    end = json.loads(line)
        except (OSError, ValueError):
            continue
        if end:
            out.append(end)
    return out


def _loop_summary(end: dict, step_text: str) -> dict:
    """One loop's account for the decision: how it ended, where its time went, its runs, files and circles."""
    runs = end.get("script_runs")
    if runs is None:      # a record written before the loop listed its runs: what it says of them
        runs = [{"rc": 0 if end.get("script_ran_ok") else None, "by": "loop"}] * (
            int(end.get("final_runs") or 0) or (1 if end.get("script_ran_ok") else 0))
    runs = list(runs)
    written = [w for w in (end.get("written") or []) if "/" in w or w in step_text]
    calls = int(end.get("model_calls") or 0)
    wall = float(end.get("wall_s") or 0.0)
    exec_s = float(end.get("tool_s") or 0.0) + float(end.get("final_run_s") or 0.0)
    circles = []
    comp = int(end.get("compactions") or 0) + int(end.get("history_dropped") or 0)
    if comp >= 5 and comp >= _COMPACTION_STORM * max(calls, 1):
        circles.append(f"{comp} compactions in {calls} model calls")
    if int(end.get("reread_notes") or 0) >= _REREADS:
        circles.append(f"{end.get('reread_notes')} re-reads of unchanged files")
    if str(end.get("stop")) == "repeated-call budget":
        circles.append("ended on repeated identical calls")
    if not runs and calls >= 20:
        circles.append(f"never ran the step's script in {calls} model calls")
    return {"stop": end.get("stop"), "wall_s": round(wall, 1), "exec_s": round(exec_s, 1),
            "exec_share": round(exec_s / wall, 2) if wall > 0 else 0.0, "model_calls": calls,
            "budget_tokens": int(end.get("budget_tokens", end.get("tokens")) or 0), "runs": len(runs),
            "runs_ok": sum(1 for r in runs if r.get("rc") == 0 and not r.get("timed_out")), "written": written[:20],
            "circles": circles, "progress": bool(runs) and bool(written) and not circles, "script_runs": runs}


def step_evidence(work_dir, n: int, step, ctx) -> dict:
    """What the engine recorded about step `n`'s try that ran out of budget: the runs of its script (the executor's
    and the loops'), the timeouts at the step's execution timeout, the kills without a traceback, and each loop's
    account (`_loop_summary`). Never raises: a record that cannot be read is left out."""
    from cmbagent_lg.context import effective_code_execution_timeout

    wd = Path(work_dir) if work_dir else None
    timeout = int(effective_code_execution_timeout(ctx, step))
    step_text = " ".join([getattr(step, "sub_task", "") or ""] + list(getattr(step, "bullet_points", None) or []))
    ev = {"step": n, "code_execution_timeout": timeout, "runs": [], "loops": []}
    if wd is None:
        return ev
    try:
        ev["runs"] = _executor_runs(wd, n, timeout)
    except Exception:  # noqa: BLE001
        pass
    try:
        ev["loops"] = [_loop_summary(e, step_text) for e in _loop_records(wd / "logs", n)]
    except Exception:  # noqa: BLE001
        pass
    runs = ev["runs"] + [dict(r, by=r.get("by") or "loop") for lp in ev["loops"] for r in lp.pop("script_runs")]
    ev["n_runs"] = len(runs)
    ev["timeouts_at_limit"] = sum(1 for r in runs if r.get("timed_out") and int(r.get("timeout_s") or 0) >= timeout)
    ev["killed_without_traceback"] = sum(
        1 for r in runs if not r.get("traceback") and not r.get("timed_out")
        and (r.get("rc") in (-9, 137) or (r.get("oom_text") and r.get("rc") not in (0, None))))
    ev["progress"] = any(lp["progress"] for lp in ev["loops"]) and \
        sum(1 for lp in ev["loops"] if lp["circles"]) * 2 <= len(ev["loops"])
    ev["circles"] = sorted({c for lp in ev["loops"] for c in lp["circles"]})
    return ev


# ── the decision ─────────────────────────────────────────────────────────


def memory_gb() -> Optional[float]:
    """The memory this process may use, in GB: a cgroup limit, else the scheduler's per-node allocation
    (`SLURM_MEM_PER_NODE`, MB), else the machine's physical memory; None when none can be read."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(path).read_text().strip()
            if raw.isdigit() and int(raw) < 1 << 60:
                return round(int(raw) / 1e9, 1)
        except OSError:
            continue
    mem = os.environ.get("SLURM_MEM_PER_NODE")
    if mem and mem.isdigit():
        return round(int(mem) / 1e3, 1)
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9, 1)
    except (ValueError, OSError, AttributeError):
        return None


def _needs(n: int, limit: str, current, evidence: str, factor: float = 2.0) -> dict:
    suggested = None
    if isinstance(current, (int, float)) and current:
        suggested = round(current * factor, 1) if isinstance(current, float) and current < 100 else int(current * factor)
    return {"step": n, "limit": limit, "current": current, "suggested": suggested, "unit": UNITS[limit],
            "evidence": evidence}


def _loop_limit(loop: dict, ctx) -> Optional[tuple]:
    """(limit, current) of the budget that ended a loop, None when no budget ended it."""
    stop = str(loop.get("stop") or "")
    if stop.startswith("wall-time"):
        return "engineer_loop_max_wall_s", float(ctx.engineer_loop_max_wall_s)
    if stop.startswith("token"):
        return "engineer_loop_max_tokens", int(ctx.engineer_loop_max_tokens)
    if stop.startswith("tool-call") or stop.startswith("model-call"):
        return "engineer_loop_max_tool_calls", int(ctx.engineer_loop_max_tool_calls)
    return None


def decide(n: int, evidence: dict, tries: list, ctx, redo_round: int, outcome: Optional[dict] = None) -> dict:
    """{"decision": "needs_resources" | "redo" | "halt", "needs_resources": {...} or None, "why": text} for step
    `n`, which ran out of budget on try `redo_round + 1` of its goal. `evidence` is this try's (`step_evidence`);
    `tries` the evidence of the goal's earlier tries, oldest first; `ctx` the step's context. Rules in the module
    docstring."""
    timeout = evidence.get("code_execution_timeout")
    if evidence.get("timeouts_at_limit", 0) >= _REPEATS:
        return {"decision": "needs_resources", "why": "the script needs more time than the step's execution timeout",
                "needs_resources": _needs(n, "code_execution_timeout", timeout,
                                          f"{evidence['timeouts_at_limit']} of {evidence.get('n_runs')} runs of "
                                          f"codebase/step_{n}.py were stopped at the {timeout} s execution timeout")}
    if evidence.get("killed_without_traceback", 0) >= _REPEATS:
        gb = memory_gb()
        return {"decision": "needs_resources", "why": "the script was killed for memory",
                "needs_resources": _needs(n, "memory", gb,
                                          f"{evidence['killed_without_traceback']} runs of codebase/step_{n}.py were "
                                          "killed without a traceback (exit -9 or an out-of-memory message)")}
    for lp in evidence.get("loops") or []:
        if str(lp.get("stop") or "").startswith("wall-time") and lp.get("exec_share", 0) >= _EXEC_SHARE:
            return {"decision": "needs_resources", "why": "the loop's wall budget went to running the step's code",
                    "needs_resources": _needs(n, "engineer_loop_max_wall_s", float(ctx.engineer_loop_max_wall_s),
                                              f"a loop ended on its {ctx.engineer_loop_max_wall_s:.0f} s wall budget "
                                              f"after {lp['exec_s']:.0f} s ({lp['exec_share']:.0%}) of running "
                                              "commands")}
    if redo_round < max_step_redos(ctx):
        why = "the step is revised and run again"
        if evidence.get("circles"):
            why += " (its loops went in circles: " + "; ".join(evidence["circles"][:3]) + ")"
        return {"decision": "redo", "why": why, "needs_resources": None}
    chain = list(tries) + [evidence]
    if chain and all(t.get("progress") for t in chain):
        last = (evidence.get("loops") or [])[-1:] or []
        named = _loop_limit(last[0], ctx) if last else None
        reason = str((outcome or {}).get("reason") or "")
        if named is None and "loop-engineer attempts used up their budget" in reason:
            wall = sum(lp.get("wall_s", 0) for lp in evidence.get("loops") or [])
            factor = float(getattr(ctx, "engineer_loop_step_factor", 3.0) or 3.0)
            named = (("engineer_loop_max_wall_s", float(ctx.engineer_loop_max_wall_s))
                     if wall >= factor * float(ctx.engineer_loop_max_wall_s) - 60
                     else ("engineer_loop_max_tokens", int(ctx.engineer_loop_max_tokens)))
        if named is not None:
            return {"decision": "needs_resources", "why": "every try of the step made progress and ran out of budget",
                    "needs_resources": _needs(n, named[0], named[1],
                                              f"{len(chain)} tries of the step's goal each ran its script and wrote "
                                              f"files before their loops ran out of budget ({last[0].get('stop')})"
                                              if last else f"{len(chain)} tries made progress")}
    why = "the step's goal was revised %d time(s) and still ran out of budget" % redo_round
    if evidence.get("circles"):
        why += "; its loops went in circles (" + "; ".join(evidence["circles"][:3]) + "), not a resource problem"
    return {"decision": "halt", "why": why, "needs_resources": None}


def write_record(work_dir, n: int, record: dict) -> Optional[Path]:
    """`logs/step_N_exhaustion_K.json` (K counts the step number's records); None when it cannot be written."""
    if not work_dir:
        return None
    logs = Path(work_dir) / "logs"
    try:
        logs.mkdir(parents=True, exist_ok=True)
        k = 1 + len(list(logs.glob(f"step_{n}_exhaustion_*.json")))
        p = logs / f"step_{n}_exhaustion_{k}.json"
        p.write_text(json.dumps(record, indent=1, default=str))
        return p
    except OSError:
        return None
