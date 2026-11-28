"""The step's attempt cap, and the one grace attempt.

A step may use `PlanContext.max_n_attempts` engineer attempts. One case gets one more:
a contradiction between the deterministic post-run check and the step evaluator that is
settled on the LAST allowed attempt. The engineer is then told which instruction stands
(`output_conflict_note`, or the bounce that names the file to leave alone), and without
another attempt the step would end before it could act on it.

Granted at most once per step, by exactly two callers:
  * `step_evaluator`, when `arbitrate_with_step_evaluator` settled a disagreement about
    a path on this rejection (a waiver, with or without an earlier bounce);
  * `output_postcondition`, when it sent the attempt back for modifying or deleting a
    file the sub-task says to leave unchanged.
A bounce for a declared output that was not written, a crash, an ordinary rejection and
every other way of reaching the cap end the step as before.

`attempt_cap(state, ctx)` is what every router of the graph compares `attempts` with:
`max_n_attempts`, plus one once `grace_attempt` is in state. The grace attempt is an
ordinary attempt in every other respect. The engineer node bumps `attempts` to cap + 1,
so its script, log, verdict and history tag carry that number and collide with nothing;
it runs under the same execution timeout; the pre-flight checks, the evaluators and the
escape hatches treat it as the last attempt. Nothing grants a second one: the grant
requires `attempts == max_n_attempts` and no `grace_attempt` in state, so a step uses at
most `max_n_attempts + 1` attempts.

`deep_research` reads the step's `attempts` as before (cap + 1 counts as a spent budget
for the replanner) and copies `grace_attempt: true` and `grace_reason` into the step's
outcome, so the run record says which steps used one and why.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

GRACE_KEY = "grace_attempt"


def base_cap(ctx) -> int:
    """`max_n_attempts` of the run."""
    try:
        return int(getattr(ctx, "max_n_attempts", 3))
    except (TypeError, ValueError):
        return 3


def attempt_cap(state, ctx) -> int:
    """How many engineer attempts this step may use: `max_n_attempts`, plus one once a
    grace attempt has been granted."""
    granted = isinstance((state or {}).get(GRACE_KEY), dict)
    return base_cap(ctx) + (1 if granted else 0)


def grace_note(state, attempts: int, ctx) -> Optional[str]:
    """The line the engineer reads on the grace attempt; None on every other attempt."""
    rec = (state or {}).get(GRACE_KEY)
    if not isinstance(rec, dict) or attempts != rec.get("attempt"):
        return None
    return (f"**This is one extra attempt beyond the usual {base_cap(ctx)}, granted once "
            f"because {rec.get('reason')}. No further attempt follows.**")


def grant_grace_attempt(state, ctx, source: str, reason: str) -> dict:
    """The state update that grants the step's one grace attempt, or `{}`.

    `{}` unless the attempt being judged is exactly the last one `max_n_attempts` allows
    and no grace attempt was granted to this step before. `source` names the caller
    ("step_evaluator_conflict" or "protected_file_bounce"); `reason` is one clause that
    completes "granted once because ...". Logged, and written to
    `logs/step_N_grace_attempt.json`. Never raises."""
    try:
        state = state or {}
        if isinstance(state.get(GRACE_KEY), dict):
            return {}
        attempts = int(state.get("attempts", 0) or 0)
        cap = base_cap(ctx)
        if attempts != cap:
            return {}
        n = state.get("step_number", 1) or 1
        record = {
            "step_number": n,
            "granted_after_attempt": attempts,
            "attempt": attempts + 1,
            "source": source,
            "reason": " ".join(str(reason or "").split()),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        print(f"[grace_attempt] step {n}: attempt {attempts} was the last of {cap} and "
              f"{record['reason']} → one extra attempt ({attempts + 1}), no more",
              file=sys.stderr, flush=True)
        work_dir = state.get("work_dir")
        if work_dir:
            try:
                logs = Path(work_dir).expanduser() / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / f"step_{n}_grace_attempt.json").write_text(json.dumps(record, indent=2))
            except Exception:  # noqa: BLE001 - the record must never cost the attempt
                pass
        return {GRACE_KEY: record}
    except Exception as e:  # noqa: BLE001 - bookkeeping must never break the graph
        print(f"[grace_attempt] not granted (non-fatal): {e}", file=sys.stderr, flush=True)
        return {}


def outcome_fields(sub_state) -> dict:
    """`{"grace_attempt": True, "grace_reason": ...}` for a step that was granted one,
    else `{}`: what `deep_research` adds to the step's outcome."""
    rec = (sub_state or {}).get(GRACE_KEY)
    if not isinstance(rec, dict):
        return {}
    return {"grace_attempt": True, "grace_reason": rec.get("reason")}


__all__ = [
    "attempt_cap",
    "base_cap",
    "grace_note",
    "grant_grace_attempt",
    "outcome_fields",
]
