"""What the deterministic checks told the engineer, kept for the step evaluator.

Between two step-evaluator calls the engineer can receive messages no model wrote:
`output_postcondition` sends a clean run back for a file it did not write or a file it
should not have changed, `static_preflight` refuses a script that does not parse or
never prints, `api_preflight` returns a script that uses a name the installed packages
do not have, and so on. `step_feedback_history` holds only the evaluator's own feedback,
so the evaluator saw a script change for a reason it had no record of, and had to guess
at where the instruction came from.

Each such message is recorded here as one short entry: which check, on which attempt,
one line saying what it found and what the engineer was told, and the paths involved.
The entries since the evaluator's last verdict are rendered into its prompt, labelled as
produced by code, with one instruction: when a check's instruction contradicts the
sub-task as written, say so in the feedback and judge by the sub-task. The evaluator's
verdict schema is unchanged.

State: `deterministic_messages` (the entries since the step evaluator's last verdict,
oldest first, at most `MAX_KEPT`) and `deterministic_messages_dropped` (how many older
ones were dropped from that list). `step_evaluator` empties both when the model returns
a verdict; an evaluator error or a failed-closed attempt keeps them, because no verdict
of the evaluator's own followed. A step with no such message has neither key and its
prompt is byte-for-byte what it was.

BOUNDED three times: an entry's reason is one line of at most `MAX_REASON` characters
and lists at most `MAX_PATHS` paths of at most `MAX_PATH` characters each (the rest are
counted); state keeps the newest `MAX_KEPT` entries; the rendering shows the newest
`MAX_SHOWN` and at most `MAX_BLOCK` characters of them, dropping the oldest first and
saying how many are not shown.
"""

from __future__ import annotations

from typing import Iterable, List, Optional

MAX_KEPT = 12       # entries kept in state
MAX_SHOWN = 6       # entries rendered into the prompt
MAX_REASON = 220    # characters of an entry's reason
MAX_PATHS = 4       # paths listed per entry
MAX_PATH = 100      # characters of one path
MAX_BLOCK = 2000    # characters of all rendered entries together

MESSAGES_KEY = "deterministic_messages"
DROPPED_KEY = "deterministic_messages_dropped"


def _one_line(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _short_path(path, limit: int = MAX_PATH) -> str:
    path = " ".join(str(path or "").split())
    return path if len(path) <= limit else "..." + path[-(limit - 3):]


def entry(check: str, attempt, reason: str, paths: Iterable = ()) -> dict:
    """One message: `{"check", "attempt", "reason", "paths", "more_paths"}`, already
    shortened, so what state holds is what the prompt can show."""
    seen: List[str] = []
    for p in paths or ():
        p = _short_path(p)
        if p and p not in seen:
            seen.append(p)
    return {
        "check": _one_line(check, 60),
        "attempt": attempt if isinstance(attempt, int) else None,
        "reason": _one_line(reason, MAX_REASON),
        "paths": seen[:MAX_PATHS],
        "more_paths": max(0, len(seen) - MAX_PATHS),
    }


def extend(state, entries: Iterable[dict]) -> dict:
    """The state update that appends `entries` to the step's record; `{}` when there is
    nothing to add. `state` is the graph state, or None / `{}` to start a new record."""
    new = [e for e in (entries or ()) if isinstance(e, dict)]
    if not new:
        return {}
    state = state or {}
    kept = [e for e in (state.get(MESSAGES_KEY) or []) if isinstance(e, dict)] + new
    dropped = int(state.get(DROPPED_KEY) or 0)
    if len(kept) > MAX_KEPT:
        dropped += len(kept) - MAX_KEPT
        kept = kept[-MAX_KEPT:]
    return {MESSAGES_KEY: kept, DROPPED_KEY: dropped}


def add(state, check: str, attempt, reason: str, paths: Iterable = ()) -> dict:
    """`extend` with one entry. Never raises: a record that cannot be written must not
    cost the check that wanted to write it."""
    try:
        return extend(state, [entry(check, attempt, reason, paths)])
    except Exception:  # noqa: BLE001
        return {}


def cleared() -> dict:
    """The state update that empties the record (the step evaluator gave a verdict)."""
    return {MESSAGES_KEY: [], DROPPED_KEY: 0}


def _line(e: dict) -> str:
    attempt = e.get("attempt")
    head = f"attempt {attempt}, " if isinstance(attempt, int) else ""
    reason = str(e.get("reason") or "")
    line = f"  - {head}`{e.get('check')}`: {reason}" + ("" if reason.endswith(".") else ".")
    paths = [p for p in (e.get("paths") or []) if p]
    if paths:
        more = int(e.get("more_paths") or 0)
        line += " Paths: " + ", ".join(f"`{p}`" for p in paths) + (
            f" (and {more} more)" if more else "") + "."
    return line


def render_entries(messages, dropped: int = 0) -> str:
    """The entry lines for the step evaluator's prompt, oldest first; "" when there is
    no message. At most `MAX_SHOWN` entries and `MAX_BLOCK` characters: the oldest are
    left out first and the first line says how many."""
    entries = [e for e in (messages or []) if isinstance(e, dict)]
    if not entries:
        return ""
    lines = [_line(e) for e in entries]
    hidden = int(dropped or 0)
    if len(lines) > MAX_SHOWN:
        hidden += len(lines) - MAX_SHOWN
        lines = lines[-MAX_SHOWN:]
    while len(lines) > 1 and sum(len(x) + 1 for x in lines) > MAX_BLOCK:
        lines.pop(0)
        hidden += 1
    if hidden:
        lines.insert(0, f"  ({hidden} earlier message(s) of these checks on this step are "
                        f"not shown.)")
    return "\n".join(lines)


def render_for(state) -> str:
    """`render_entries` on the graph state."""
    state = state or {}
    return render_entries(state.get(MESSAGES_KEY), state.get(DROPPED_KEY) or 0)


__all__ = [
    "MAX_KEPT",
    "MAX_SHOWN",
    "MAX_REASON",
    "MAX_PATHS",
    "MAX_PATH",
    "MAX_BLOCK",
    "entry",
    "extend",
    "add",
    "cleared",
    "render_entries",
    "render_for",
]
