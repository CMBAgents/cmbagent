"""Numbers a step wrote under one key name that differ by orders of magnitude: no model.

A run can end with an answer file in which two branches hold the same quantity, each
computed by a different step, and the two differ by many orders of magnitude because one
step left a factor out. Each step was judged on its own stdout, of which the evaluator
sees the head and the tail, and nothing compared the two branches. Seen once on a
benchmark run: two estimates of one quantity eleven orders of magnitude apart, every
step verdict "fulfilled".

There is no node that assembles a run's answer: the step that writes the final file is an
ordinary engineer step, judged by the step evaluator. So the comparison is made there,
for every step, on the JSON files the attempt wrote (`scan_outputs`), and reaches the
evaluator as facts in its NUMBERS IN THE FILES THIS ATTEMPT WROTE section
(`prompts.render_output_value_facts`). No attempt is refused or sent back by this module:
whether two values that share a key name are the same quantity is the evaluator's call.

`find_gaps(obj)` on one parsed JSON document:

  * every number is named by the key it is stored under (list positions do not count).
    A key that names a statistic and not a quantity (`value`, `mean`, `std`, ...) is
    joined to the key above it, so `{"width": {"value": 2}, "height": {"value": 9000}}`
    compares nothing. A number stored directly under an index of a series (sibling
    keys such as `b1`, `b2`, `b10` or `0-10`, `10-20`: each with a digit, all with the
    same letters) has no name of its own and is not compared: the same bin labels
    recur under quantities that have nothing to do with each other;
  * the numbers of one name are sorted by absolute value (zeros and non-finite values
    left out). If two consecutive ones differ by more than `GAP_FACTOR` (1000), the
    largest such gap splits them into a low and a high group;
  * the split is reported only if it follows the structure: at some depth, the keys on
    the way to the low group and to the high group are disjoint (`route_a` against
    `route_b`). A gap inside one list or one branch is not reported.

    {"route_a": {"x1": {"amplitude": 5.0e10}, "x2": {"amplitude": 8.7e10}},
     "route_b": {"x1": {"amplitude": 0.82},   "x2": {"amplitude": 1.40}}}

gives one finding: `amplitude` under `route_a` and under `route_b`, factor 3.6e10.

Bounded: files of at most `MAX_FILE_BYTES`, the first `MAX_FILES` JSON files of the
manifest, `MAX_LEAVES` numbers per file, `MAX_FINDINGS` findings in all, `MAX_KEYS` keys
named per group. Never raises: a file that is absent (a remote run), unreadable or not
JSON gives no finding.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import List, Optional

GAP_FACTOR = 1e3
MAX_FILE_BYTES = 2_000_000
MAX_FILES = 8
MAX_LEAVES = 50_000
MAX_FINDINGS = 4
MAX_KEYS = 3
MAX_KEY = 40

# Keys that say which statistic a number is, not which quantity.
_GENERIC = {
    "value", "values", "val", "mean", "median", "mode", "std", "stdev", "var", "variance",
    "min", "max", "sum", "total", "n", "count", "counts", "err", "error", "errors", "sigma",
    "lo", "hi", "low", "high", "lower", "upper", "estimate", "result", "results", "data",
    "x", "y", "best", "fit", "central", "nominal",
}


def _is_series(keys) -> bool:
    """Keys that index one series (`b1`, `b2`, `b10`; `0-10`, `10-20`): two or more,
    each with a digit, all with the same letters."""
    if len(keys) < 2:
        return False
    skeletons = set()
    for k in keys:
        k = str(k)
        if not any(c.isdigit() for c in k):
            return False
        skeletons.add("".join(c for c in k.lower() if c.isalpha()))
    return len(skeletons) == 1


def _leaves(obj, path, out):
    if len(out) >= MAX_LEAVES:
        return
    if isinstance(obj, dict):
        series = _is_series(list(obj))
        for k, v in obj.items():
            # A number stored under an index of a series is named by no key of its own.
            if series and not isinstance(v, dict):
                continue
            _leaves(v, path + (str(k),), out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _leaves(v, path, out)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if path and math.isfinite(obj) and obj != 0:
            out.append((path, abs(float(obj))))


def _name(path):
    """`(quantity name, branch)`: the last key, joined to the one above it when it only
    names a statistic; the branch is what is left of the path."""
    if path[-1].lower() in _GENERIC and len(path) > 1:
        return path[-2] + "." + path[-1], path[:-2]
    return path[-1], path[:-1]


def _num(v: float) -> str:
    return f"{v:.2g}" if 1e-2 <= v < 1e4 else f"{v:.1e}"


def _short(key: str) -> str:
    key = " ".join(str(key).split())
    return key if len(key) <= MAX_KEY else key[: MAX_KEY - 3] + "..."


def find_gaps(obj, factor: float = GAP_FACTOR) -> List[dict]:
    """The findings for one parsed JSON document, largest gap first:
    `{"name", "low": {"keys", "more_keys", "n", "min", "max"}, "high": {...}, "factor"}`."""
    leaves: list = []
    _leaves(obj, (), leaves)
    groups: dict = {}
    for path, v in leaves:
        name, branch = _name(path)
        groups.setdefault(name, []).append((v, branch))
    found = []
    for name, items in groups.items():
        if len(items) < 2 or len({b for _v, b in items}) < 2:
            continue
        items.sort(key=lambda t: t[0])
        cut, gap = 0, 0.0
        for i in range(1, len(items)):
            r = items[i][0] / items[i - 1][0]
            if r > gap:
                cut, gap = i, r
        if gap <= factor:
            continue
        low, high = items[:cut], items[cut:]
        depth = min(len(b) for _v, b in items)
        for level in range(depth):
            lk = {b[level] for _v, b in low}
            hk = {b[level] for _v, b in high}
            if lk.isdisjoint(hk):
                break
        else:
            continue

        def side(part, keys):
            keys = sorted(keys)
            return {"keys": [_short(k) for k in keys[:MAX_KEYS]],
                    "more_keys": max(0, len(keys) - MAX_KEYS), "n": len(part),
                    "min": part[0][0], "max": part[-1][0]}

        found.append({"name": _short(name), "low": side(low, lk), "high": side(high, hk),
                      "factor": gap})
    found.sort(key=lambda f: -f["factor"])
    return found


def scan_outputs(work_dir, manifest) -> List[dict]:
    """`find_gaps` on the JSON files of an attempt's manifest (`[{"path", "bytes"}, ...]`,
    paths relative to `work_dir`); each finding carries its file's `path`."""
    out: List[dict] = []
    try:
        if not work_dir or not manifest:
            return out
        root = Path(work_dir)
        seen = 0
        for entry in manifest:
            if len(out) >= MAX_FINDINGS or seen >= MAX_FILES:
                break
            rel = entry.get("path") if isinstance(entry, dict) else None
            if not rel or not str(rel).lower().endswith(".json"):
                continue
            size = entry.get("bytes")
            if isinstance(size, int) and size > MAX_FILE_BYTES:
                continue
            seen += 1
            try:
                f = root / rel
                if not f.is_file() or f.stat().st_size > MAX_FILE_BYTES:
                    continue
                doc = json.loads(f.read_text())
                for g in find_gaps(doc):
                    out.append({"path": str(rel), **g})
            except (OSError, ValueError, RecursionError):
                continue
    except Exception:  # noqa: BLE001: a note for the evaluator must never cost the verdict
        return out
    return out[:MAX_FINDINGS]


def _side(s: dict) -> str:
    keys = ", ".join(f"`{k}`" for k in s.get("keys", []))
    if s.get("more_keys"):
        keys += f" and {s['more_keys']} more"
    n = s.get("n", 0)
    rng = (_num(s["min"]) if n == 1 or s["min"] == s["max"]
           else f"{_num(s['min'])} to {_num(s['max'])}")
    return f"under {keys} ({n} value{'s' if n != 1 else ''}, {rng})"


def render_facts(findings: Optional[List[dict]]) -> str:
    """One line per finding for the evaluator's prompt, "" when there is none."""
    lines = []
    for f in (findings or [])[:MAX_FINDINGS]:
        try:
            lines.append(
                f"  - `{f['path']}`: the numbers stored as `{f['name']}` {_side(f['high'])} and "
                f"{_side(f['low'])} differ by a factor of at least {_num(f['factor'])}.")
        except (KeyError, TypeError, ValueError):
            continue
    return "\n".join(lines)


__all__ = ["GAP_FACTOR", "MAX_FILE_BYTES", "MAX_FILES", "MAX_FINDINGS", "find_gaps",
           "scan_outputs", "render_facts"]
