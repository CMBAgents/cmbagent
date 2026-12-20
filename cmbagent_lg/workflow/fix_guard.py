"""What a review's fix step may not do to the answer it was given, and which version stands after one fails: no model.

Before review step K the outputs are copied to `logs/pre_review_K/` (`review.backup_outputs`). Copy K is therefore the
version review round K read and raised findings on, and, for K > 1, the version fix step K-1 left.

**Numbers a fix step lost** (`lost_numbers`, `lost_by_fix`). In one benchmark run a fix step replaced a finite number
of a correct answer by -Infinity and the step evaluator passed it. A fix step is not accepted when an entry of a
structured output is NaN, infinite or null where the copy taken before the step holds a finite number. Compared: the
`.json`, `.jsonl`, `.csv` and `.tsv` files of at most `MAX_FILE_BYTES` that are in the copy and on disk with another
content.
  * An entry is a place: the keys and list positions that lead to a value, or the column and row of a table. Text that
    spells a number, NaN, an infinity or a missing value ("", "null", "n/a", ...) is read as that. A whole object or
    list that held a finite number and is now null counts as one entry.
  * An entry that was not a finite number before never counts.
  * Positions of two lists of different lengths correspond only as far as the shorter one, and only when the earlier
    list held no non-finite number: otherwise a value already non-finite that moved would be read as a new one.
  * Not looked at: an entry or a file that is gone, a file that no longer parses, binary formats, prose.

**The version put back after a failed fix step** (`choose_version`). Every copy was rejected by the review round that
followed it, so "the newest version no review rejected" does not exist, and a finding carries no severity the engine
could compare. What the engine knows: a later copy came from a fix step that was accepted, in which an engineer
checked the earlier round's findings by running code, while the later round's findings are claims of a reviewer that
runs no code, which no step has settled. So the newest copy stands, unless the engine itself can show that it is
worse: a copy that lost a number which any earlier copy holds is passed over, and the next older one is tried. The
oldest copy has nothing before it and is never passed over.
Where this is wrong: a fix step that was accepted and wrote a wrong but finite number keeps its version, although the
next round named the fault; and a fix that rightly made a number undefined is undone."""

from __future__ import annotations

import csv
import filecmp
import io
import json
import math
import sys
from pathlib import Path
from typing import List, Optional

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 1000          # entries collected per comparison
SHOWN = 20                  # entries named to the engineer and kept in a record
_SUFFIXES = (".json", ".jsonl", ".csv", ".tsv")
_MISSING = {"", "null", "none", "na", "n/a", "<na>", "nan", "-"}


def _finite(v) -> Optional[bool]:
    """True: a finite number. False: NaN, an infinity or a missing value. None: anything else."""
    if v is None:
        return False
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return True
    if isinstance(v, float):
        return math.isfinite(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _MISSING:
            return False
        try:
            return math.isfinite(float(s))
        except ValueError:
            return None
    return None


def _holds(v, what: bool) -> bool:
    """Whether a value, or any value inside it, is a finite number (`what` True) or a non-finite one (False)."""
    if isinstance(v, dict):
        return any(_holds(x, what) for x in v.values())
    if isinstance(v, list):
        return any(_holds(x, what) for x in v)
    return _finite(v) is what


def _compare(before, after, place: str, out: list) -> None:
    if len(out) >= MAX_ENTRIES:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for k, v in before.items():
            if k in after:
                _compare(v, after[k], f"{place}.{k}" if place else str(k), out)
    elif isinstance(before, list) and isinstance(after, list):
        if len(before) == len(after) or not _holds(before, False):
            for i, (b, a) in enumerate(zip(before, after)):
                _compare(b, a, f"{place}[{i}]", out)
    elif isinstance(before, (dict, list)):
        if _finite(after) is False and _holds(before, True):
            out.append({"entry": place or "(the whole file)", "before": "finite numbers", "after": _text(after)})
    elif _finite(before) is True and _finite(after) is False:
        out.append({"entry": place or "(the whole file)", "before": _text(before), "after": _text(after)})


def _text(v) -> str:
    s = v if isinstance(v, str) and v.strip() else json.dumps(v)
    return s if len(s) <= 40 else s[:37] + "..."


def _table(text: str, delimiter: str) -> dict:
    """{column: [cells]} of a delimited table; the column names are the first row when it holds no number."""
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if r and not r[0].lstrip().startswith("#")]
    if not rows:
        return {}
    width = max(len(r) for r in rows)
    names = [f"column {i + 1}" for i in range(width)]
    if not any(_finite(c) is True for c in rows[0]):
        head, rows = rows[0], rows[1:]
        for i, c in enumerate(head):
            if c.strip() and c.strip() not in names:
                names[i] = c.strip()
    # A cell a short row does not have is False: neither a number nor a missing value (`_finite`).
    return {names[i]: [r[i] if i < len(r) else False for r in rows] for i in range(width)}


def _read(p: Path):
    """The parsed content of a structured output; raises ValueError or OSError when there is none to compare."""
    if p.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("too large")
    text = p.read_text(encoding="utf-8", errors="replace")
    kind = p.suffix.lower()
    if kind == ".json":
        return json.loads(text)
    if kind == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    try:
        return _table(text, "\t" if kind == ".tsv" else ",")
    except csv.Error as e:
        raise ValueError(str(e)) from e


def lost_numbers(before: Path, after: Path) -> List[dict]:
    """The entries of the structured outputs under `before` that hold a finite number there and a non-finite one under
    `after`: [{"file", "entry", "before", "after"}], at most `MAX_ENTRIES`. Never raises."""
    out: List[dict] = []
    before, after = Path(before), Path(after)
    try:
        files = sorted(p for p in before.rglob("*") if p.suffix.lower() in _SUFFIXES and p.is_file())
    except OSError:
        return out
    for b in files:
        rel = b.relative_to(before)
        a = after / rel
        found: list = []
        try:
            if not a.is_file() or filecmp.cmp(b, a, shallow=False):
                continue
            _compare(_read(b), _read(a), "", found)
        except (OSError, ValueError, RecursionError):
            continue
        out += [{"file": str(rel), **f} for f in found]
        if len(out) >= MAX_ENTRIES:
            break
    return out[:MAX_ENTRIES]


def copies(work_dir) -> List[int]:
    """The review rounds K whose copy `logs/pre_review_K/` is usable, oldest first."""
    found = []
    for p in (Path(work_dir) / "logs").glob("pre_review_*"):
        tail = p.name.rsplit("_", 1)[1]
        if tail.isdigit() and (p / "list.json").is_file():
            found.append(int(tail))
    return sorted(found)


def _files(work_dir, k: int) -> Path:
    return Path(work_dir) / "logs" / f"pre_review_{k}" / "files"


def _named(entries: list, most: int = 5) -> str:
    more = len(entries) - most
    return ("; ".join(f"{e['file']}: {e['entry']} was {e['before']}, is {e['after']}" for e in entries[:most])
            + (f"; and {more} more" if more > 0 else ""))


def lost_by_fix(work_dir, step) -> List[dict]:
    """The numbers the review's fix step `step` lost: its outputs now against the newest copy, the one taken before
    it. [] for any other step. Never raises."""
    if getattr(step, "kind", None) != "review" or not work_dir:
        return []
    try:
        rounds = copies(work_dir)
        return lost_numbers(_files(work_dir, rounds[-1]), Path(work_dir)) if rounds else []
    except Exception as e:  # noqa: BLE001 - a check that cannot answer lets the step through as before
        print(f"[fix_guard] check skipped (non-fatal): {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return []


def summary(entries: list) -> str:
    """One line: what the fix step lost (the attempt's failure summary and the step's reason)."""
    n = f"{'at least ' if len(entries) >= MAX_ENTRIES else ''}{len(entries)}"
    return (f"numbers lost by the fix: {n} entr{'y' if len(entries) == 1 else 'ies'} of the outputs held a finite "
            f"number before this step and not after it: {_named(entries)}")


def report(entries: list) -> str:
    """What the engineer is told about a refused attempt."""
    lines = [f"  - `{e['file']}`: `{e['entry']}` was {e['before']}, is now {e['after']}" for e in entries[:SHOWN]]
    if len(entries) > SHOWN:
        lines.append(f"  - and {len(entries) - SHOWN} more")
    return ("These entries held a finite number before this step and are now NaN, infinite or null:\n"
            + "\n".join(lines)
            + "\nThe change made for the review's findings broke them. Find the cause in the script, correct it and "
              "rerun, so that the script computes a finite number for each of them; never type a value in. If the "
              "finding behind the change is wrong, undo the change.")


def passed_over(work_dir, version: Path, upto: int) -> Optional[dict]:
    """Why the outputs under `version` may not stand: {"against": the earlier copy, "n", "entries"} for the first of
    the copies 1..`upto` that holds a finite number where `version` holds a non-finite one; None when there is none."""
    for i in copies(work_dir):
        if i > upto:
            break
        lost = lost_numbers(_files(work_dir, i), version)
        if lost:
            return {"against": f"pre_review_{i}", "n": len(lost), "entries": lost[:SHOWN]}
    return None


def choose_version(work_dir, k: int) -> dict:
    """The copy to put back after fix step `k` failed (the rule is in the module's docstring): {"version", "round",
    "why", "passed_over": [{"version", "against", "n", "entries"}]}. Without a usable copy `k` nothing is compared and
    it is `k`, whose restore then says so."""
    skipped: list = []
    usable = [i for i in reversed(copies(work_dir)) if i <= k]
    for j in usable if k in usable else []:
        bad = passed_over(work_dir, _files(work_dir, j), j - 1)
        if bad is not None:
            skipped.append({"version": f"pre_review_{j}", **bad})
            continue
        if skipped:
            why = "; ".join(f"{s['version']} was passed over: it lost {s['n']} number(s) that {s['against']} holds "
                            f"({_named(s['entries'], 3)})" for s in skipped)
        elif j == 1:
            why = "the only version from before a review's fix step"
        else:
            why = ("the newest version left by an accepted step; no number of an earlier version is lost in it, and "
                   f"nothing settled the findings of review {j} on it")
        return {"version": f"pre_review_{j}", "round": j, "why": why, "passed_over": skipped}
    return {"version": f"pre_review_{k}", "round": k, "why": "no usable copy", "passed_over": []}


__all__ = ["choose_version", "copies", "lost_by_fix", "lost_numbers", "passed_over", "report", "summary"]
