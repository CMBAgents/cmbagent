"""The independent review at the end of every workflow (`deep_research` node `independent_review`).

After the last engineer step of the plan has been fulfilled, a reviewer that did none of the work reads what the
engineers were given and what they left behind: the task (with the caller's instructions), the scripts with line
numbers, what was run and printed (the loop transcripts, or the step logs of the one-shot engineer), the small output
files, the delivered files and the engineers' accounts. It returns at most `MAX_FINDINGS` findings, each with its
evidence and the fix or check it asks for. With findings, one engineer step is inserted after the reviewed one, told
to check each finding, fix what it confirms and refute the rest; the step after it (a final report, say) runs as
planned. At most `PlanContext.review_rounds` reviews, each of `review_samples` independent calls whose findings are
sent together.

A reply that is empty, cut at the output limit or without a findings block that can be used is a failed review,
never "no finding". The verdict "ok" is read from a reply only when its ok block holds the keys of the form and
nothing else, its braces are the only ones of the reply, and it ends the reply (`read_reply` has the whole rule,
which does not depend on how a finding might be written). One review makes up to three attempts, each
bounded by `PlanContext.review_call_timeout_s`: the review model; the same model once more with thinking off (the
registry's `no_thinking` fields) and an instruction to reply with the findings block alone; then the fallback model
(`review_fallback_model`, else the engineer's when it is another model). Inside an attempt, a request that met a
rate limit, a connection error, a timeout or a 5xx is sent again at most `RESENDS_MAX` times. A round in which no
review gave a verdict is recorded as "no_verdict": the run continues, and the reviewed step's outcome and the graph
state carry `review_unavailable`.

The prompt has a budget in characters (`prompt_budget`: `PlanContext.review_prompt_chars_small`, or `_large` for
a model with a large context window), and the reviewer must see the code it reviews. So the script of every step,
and the scripts those use, are placed first and whole, and the other parts give up space before a line of code does
(`build` has the order): the files the caller put in the run directory, the transcripts and logs, then the long
passages of the task. Code is cut only when it alone does not fit, where a function or a block begins, and the
prompt lists the line ranges that are missing. A file at the top of the run directory is not read as delivered when
the caller names it (`review_exclude_files`), when its content is the task text, or when it was there before the
first step ran and has not changed since (`split_delivered`). The prompt tells the reviewer which parts are whole
and which are cut or absent, and the findings block has a `not_seen` list for what it needed and was not shown. An
"ok" from a review whose prompt left out lines of the code, or that names such parts, is the ok of a partial
review: the round's record, the reviewed step's outcome, the status record and the graph state say so
(`review_partial`).

Ported from the benchmark's opencode+review harness (its review_phase.py), where a reviewer
of the agent's own model found the dominant cause in 4 of 6 wrong answers and raised no finding on 14 correct ones.
Every review is written to `logs/review_round_K.json`, with each of its attempts and with what its prompt showed of
every part.
"""

from __future__ import annotations

import contextvars
import fnmatch
import hashlib
import json
import json.scanner
import math
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from cmbagent_lg.workflow.router import WORKFLOW_YAML

MAX_FINDINGS = 6
# The whole `action` of an entry that asks for nothing (a check that passed, listed among the findings). An action
# that goes on after these words asks for something and stays a finding.
NO_ACTION = re.compile(r"\s*(no (further )?action|none|nothing to (do|change))"
                       r"(\s+(is\s+)?(needed|required|necessary))?[\s.!]*", re.I)
# The defaults of `PlanContext.review_prompt_chars_small` and `_large`: prompt characters (about 3 characters a token
# for code and logs). A review model whose context window is at least `LARGE_WINDOW_TOKENS` gets the large one.
BUDGET = {"small": 100_000, "large": 240_000}
LARGE_WINDOW_TOKENS = 150_000
MIN_PROMPT_CHARS = 20_000
_ENGINE_DIRS = {"codebase", "logs", "planning", "chats", "__pycache__", ".git"}
_TEXT_OUT = (".log", ".txt", ".out", ".csv", ".md", ".json")
_SKIP_CODE = re.compile(r"_(failure|bounced)_\d+\.py$")
_STEP_SCRIPT = re.compile(r"codebase/step_(\d+)\.py")
_IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import[ \t]+([^\n#]+)|import[ \t]+([^\n#]+))", re.M)
_DEFINITION = re.compile(r"(?:async[ \t]+def|def|class)[ \t]+(\w+)")
# A line of the outermost level that continues the statement before it.
_CONTINUES = re.compile(r"(else|elif|except|finally)\b")
# The loop transcript is shown with long commands and long outputs clipped to these sizes (ran, printed), the first
# pair that fits.
_LEVELS = ((1500, 3000), (1000, 2000), (600, 1200), (300, 600))
# What the list of the parts (`_notice`) and the section titles may take of a prompt.
_NOTICE_MAX = 3000
_FRAME = 700
# A file is shown with at least this many characters, or not at all.
_FILE_MIN = 300
_TASK_EXTRA = "\n\n----- INSTRUCTIONS GIVEN WITH THE TASK -----\n"
# A passage of the task (the text between two blank lines) longer than this is a long one: when the task has to give
# up space, the long passages are shortened to their beginning before any passage is left out.
_PASSAGE_MIN = 1200
# The record of what was in the run directory before the first step ran (`record_files_before`).
FILES_BEFORE = "files_before_first_step.json"
_FILES_BEFORE_MAX = 2000
# A file is a copy of the task text when it holds at least this many characters besides whitespace and all of them
# stand in the task text, or when the task text makes up this share of it.
_COPY_MIN_CHARS = 200
_COPY_SHARE = 0.9


def _read(p: Path, limit: Optional[int] = None) -> str:
    try:
        with open(p, "rb") as fh:
            data = fh.read() if limit is None else fh.read(limit)
        return data.decode("utf-8", "replace")
    except OSError:
        return ""


def _clip(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    h = n * 2 // 3
    return s[:h] + f"\n...[{len(s) - n} characters omitted]...\n" + s[-(n - h):]


def _cut(s: str, n: int, head: float = 2 / 3) -> str:
    """`s` in at most `n` characters: whole, or its beginning and its end around a line that counts what is left
    out (`head`: the share of the beginning). "" when `n` has no room for that line and some text."""
    if len(s) <= n:
        return s
    keep = n - 40
    if keep < 40:
        return ""
    h = int(keep * head)
    return s[:h] + f"\n...[{len(s) - keep} characters omitted]...\n" + s[len(s) - (keep - h):]


def number_lines(text: str) -> str:
    lines = text.splitlines()
    w = len(str(len(lines)))
    return "\n".join(f"{i + 1:>{w}}| {line}" for i, line in enumerate(lines))


def _latest_loops(logs: Path) -> list:
    """The last loop transcript of each step, in step order."""
    best: dict = {}
    for p in logs.glob("step_*_loop_attempt_*.jsonl"):
        m = re.match(r"step_(\d+)_loop_attempt_(\d+)\.jsonl$", p.name)
        if m:
            n, k = int(m.group(1)), int(m.group(2))
            if n not in best or k > best[n][0]:
                best[n] = (k, p)
    return [best[n][1] for n in sorted(best)]


def _loop_rows(work_dir) -> list:
    """The loop transcripts as rows, read once: ("name", file name), ("model", text) or ("tool", tool, path, what
    was run, what was printed)."""
    logs = Path(work_dir) / "logs"
    rows: list = []
    for p in _latest_loops(logs) if logs.is_dir() else []:
        rows.append(("name", p.name))
        for line in _read(p).splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            if r.get("kind") == "model" and (r.get("text") or "").strip():
                rows.append(("model", r["text"].strip()))
            elif r.get("kind") == "tool":
                a = r.get("args") or {}
                ran = a.get("command") or a.get("content") or json.dumps(a)
                rows.append(("tool", r.get("tool"), a.get("path", ""), str(ran), str(r.get("output", ""))))
    return rows


def _loop_items(rows: list, max_in: int, max_out: int) -> list:
    items = []
    for r in rows:
        if r[0] == "name":
            items.append(("text", f"=== {r[1]} ==="))
        elif r[0] == "model":
            items.append(("text", "ENGINEER: " + _clip(r[1], 3000)))
        else:
            items.append(("tool", f"TOOL {r[1]} {r[2]}\n--- ran ---\n{_clip(r[3], max_in)}"
                                  f"\n--- printed ---\n{_clip(r[4], max_out)}"))
    return items


def _run_logs(work_dir) -> list:
    """The logs of the final run of each step's script: [{"path", "text"}], in step order."""
    codebase = Path(work_dir) / "codebase"
    out = []
    for p in sorted(codebase.glob("step_*.log")) if codebase.is_dir() else []:
        if not _SKIP_CODE.search(p.name.replace(".log", ".py")):
            out.append({"path": f"{p.name} (the final run of the step's script)", "text": _read(p)})
    return out


def transcript(work_dir: Path, max_in: int, max_out: int) -> list:
    """What was run and printed: the loop transcripts (model texts, tool calls and outputs, clipped), then the logs
    of the steps' final runs."""
    items = _loop_items(_loop_rows(work_dir), max_in, max_out)
    for f in _run_logs(work_dir):
        items.append(("tool", f"=== {f['path']} ===\n{_clip(f['text'], max_out * 2)}"))
    return items


# ── which files a review counts as delivered ─────────────────────────────


_DELIVERED_EXT = (".json", ".md", ".txt", ".csv")
_DELIVERED_MAX_FILES = 40
_DELIVERED_LIMITS = (("", 60_000), ("data", 20_000))


def _top_files(work_dir) -> list:
    """The small text files at the top of the run directory, then those of `data/` newest first: [(relative path,
    path, read limit)]."""
    wd = Path(work_dir)
    out = []
    for sub, limit in _DELIVERED_LIMITS:
        base = wd / sub if sub else wd
        if not base.is_dir():
            continue
        files = [p for p in base.iterdir() if p.is_file() and not p.is_symlink() and p.suffix in _DELIVERED_EXT
                 and p.stat().st_size <= limit]
        files.sort(key=lambda p: (base != wd, -p.stat().st_mtime))
        out += [(str(p.relative_to(wd)), p, limit) for p in files]
    return out


def delivered_files(work_dir) -> dict:
    """{relative path: text} of the small text files at the top of the run directory and in `data/` (where callers
    such as a paper pipeline put every output), at most `_DELIVERED_MAX_FILES`, newest first within `data/`. Which
    of them a review counts as delivered is `split_delivered`'s to say."""
    return {rel: _read(p, limit) for rel, p, limit in _top_files(work_dir)[:_DELIVERED_MAX_FILES]}


def _norm(text: str) -> str:
    """A text as it is compared with another: without its whitespace."""
    return "".join(str(text).split())


def task_text(ctx) -> str:
    """The task as a review shows it: the task, then the instructions the caller gave with it."""
    extra = (getattr(ctx, "planner_append_instructions", "") or "").strip()
    return ctx.main_task + (_TASK_EXTRA + extra if extra else "")


def in_task_text(text: str, task_norm: str, main_norm: str = "") -> bool:
    """Whether a file is a copy of the task text, which the prompt shows already. `task_norm` and `main_norm` are
    the task as shown and the task alone, without whitespace (`_norm`). It is one when, whitespace apart:
    - all of it stands in the task text, in one piece (a form or a list of instructions the task quotes, or the
      task itself), and it is not a few words (`_COPY_MIN_CHARS`);
    - or the task stands in it and makes up nearly all of it (`_COPY_SHARE`: the task under a title).
    A file that holds anything else, however much of the task it repeats, is not one: a delivered value among
    repeated text is still a delivered value."""
    n = _norm(text)
    if len(n) >= _COPY_MIN_CHARS and n in task_norm:
        return True
    return len(main_norm) >= _COPY_MIN_CHARS and len(main_norm) >= _COPY_SHARE * len(n) and main_norm in n


def _excluded(rel: str, patterns) -> bool:
    """Whether the caller's `review_exclude_files` names this file: a pattern matches its relative path or its
    name."""
    posix = Path(rel).as_posix()
    return any(fnmatch.fnmatchcase(posix, pat) or fnmatch.fnmatchcase(Path(rel).name, pat) for pat in patterns)


def _exclude_patterns(ctx) -> list:
    v = getattr(ctx, "review_exclude_files", None) or []
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, (list, tuple)) else []


def _signature(p: Path, limit: int = 60_000) -> dict:
    """What tells a file from a later one of the same name: its size, its modification time and, when a review
    could show it, the digest of its content."""
    st = p.stat()
    sig = {"bytes": st.st_size, "mtime_ns": st.st_mtime_ns}
    if st.st_size <= limit:
        with open(p, "rb") as fh:
            sig["sha256"] = hashlib.sha256(fh.read()).hexdigest()
    return sig


def record_files_before(work_dir) -> None:
    """Before the first step of a run: write `logs/files_before_first_step.json`, the files at the top of the run
    directory and in `data/` with their signatures (`_signature`). A file that is still as recorded when the work
    is reviewed was put there by the caller: an input, not a deliverable. Written once and never overwritten: a
    run started again in the same directory finds the files of the first one there, and those are not inputs.
    Never raises."""
    try:
        wd = Path(work_dir)
        dest = wd / "logs" / FILES_BEFORE
        if dest.exists():
            return
        files: dict = {}
        for base in (wd, wd / "data"):
            for p in sorted(base.iterdir()) if base.is_dir() else []:
                if p.is_file() and not p.is_symlink() and len(files) < _FILES_BEFORE_MAX:
                    files[str(p.relative_to(wd))] = _signature(p)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps({"files": files}, indent=1))
    except Exception as e:  # noqa: BLE001 - without the record the content of a file still tells a copy of the task
        print(f"[independent_review] the files present before the first step were not recorded: "
              f"{type(e).__name__}: {_redact(e)[:200]}", file=sys.stderr, flush=True)


def _files_before(work_dir) -> dict:
    try:
        rec = json.loads((Path(work_dir) / "logs" / FILES_BEFORE).read_text())
        files = rec.get("files")
        return files if isinstance(files, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def split_delivered(work_dir, ctx) -> dict:
    """The small text files at the top of the run directory and in `data/` (`_top_files`), sorted into:
    - "excluded": [paths] the caller's `review_exclude_files` names; never shown;
    - "task_copies": [paths] whose content is the task text (`in_task_text`); never shown a second time;
    - "inputs": {path: text} that were in the run directory before the first step ran and have not changed since
      (`record_files_before`; none without that record); shown last, when there is room;
    - "delivered": {path: text}, the rest, at most `_DELIVERED_MAX_FILES`: what the work delivered."""
    wd = Path(work_dir)
    patterns = _exclude_patterns(ctx)
    task_norm, main_norm = _norm(task_text(ctx)), _norm(ctx.main_task)
    before = _files_before(wd)
    out: dict = {"excluded": [], "task_copies": [], "inputs": {}, "delivered": {}}
    for rel, p, limit in _top_files(wd):
        if _excluded(rel, patterns):
            out["excluded"].append(rel)
            continue
        text = _read(p, limit)
        if in_task_text(text, task_norm, main_norm):
            out["task_copies"].append(rel)
            continue
        was = before.get(rel)
        try:
            unchanged = isinstance(was, dict) and bool(was.get("sha256")) and _signature(p) == was
        except OSError:
            unchanged = False
        if unchanged:
            out["inputs"][rel] = text
        elif len(out["delivered"]) < _DELIVERED_MAX_FILES:
            out["delivered"][rel] = text
    return out


# ── what a review reads ──────────────────────────────────────────────────


def _order_code(code: list) -> list:
    """The scripts of a run directory in the order a review places them, each with its `role`:
    - "step": `codebase/step_N.py`, the script of step N as the executor ran it or took it over, in step order;
    - "used": another script that a step's script, or one it uses, imports or names;
    - "other": every other script, newest first.
    Without any step script every script is a "script", newest first. Of two scripts with the same content the
    first in this order is kept."""
    for c in code:
        m = _STEP_SCRIPT.fullmatch(Path(c["path"]).as_posix())
        c["role"], c["step"] = ("step", int(m.group(1))) if m else ("other", None)
    ordered = sorted((c for c in code if c["role"] == "step"), key=lambda c: c["step"])
    ordered += sorted((c for c in code if c["role"] != "step"), key=lambda c: -c["mtime"])
    seen, kept = set(), []
    for c in ordered:
        h = hashlib.sha256(c["text"].encode()).hexdigest()
        if h not in seen:
            seen.add(h)
            kept.append(c)
    steps = [c for c in kept if c["role"] == "step"]
    if not steps:
        for c in kept:
            c["role"] = "script"
        return kept
    queue = list(steps)
    while queue:
        text = queue.pop()["text"]
        words = set(re.findall(r"[A-Za-z_]\w*", " ".join(" ".join(g for g in m.groups() if g)
                                                         for m in _IMPORT.finditer(text))))
        for c in kept:
            if c["role"] == "other" and (Path(c["path"]).stem in words or Path(c["path"]).name in text):
                c["role"] = "used"
                queue.append(c)
    return steps + [c for c in kept if c["role"] == "used"] + [c for c in kept if c["role"] == "other"]


def collect(work_dir, ctx) -> dict:
    """Everything the reviewer may read, from the run directory and the run context."""
    wd = Path(work_dir)
    extra = (getattr(ctx, "planner_append_instructions", "") or "").strip()
    top = split_delivered(wd, ctx)
    at_top = set(top["delivered"]) | set(top["inputs"]) | set(top["task_copies"]) | set(top["excluded"])
    patterns = _exclude_patterns(ctx)
    b = {"task": task_text(ctx), "task_main": ctx.main_task, "task_extra": extra, "code": [], "outputs": [],
         "reports": [], "other": [], "work_dir": wd,
         "delivered": [{"path": k, "text": v} for k, v in top["delivered"].items()],
         "inputs": [{"path": k, "text": v} for k, v in top["inputs"].items()],
         "task_copies": list(top["task_copies"]), "excluded": list(top["excluded"])}
    code = []
    for root, dirs, files in os.walk(wd):
        rel_root = Path(root).relative_to(wd)
        top_dir = rel_root.parts[0] if rel_root.parts else ""
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__" and not d.endswith("_scratch")
                         and not d.endswith("_loop_outputs") and len(rel_root.parts) < 3)
        for f in sorted(files):
            p = Path(root) / f
            rel = str(p.relative_to(wd))
            if not p.is_file() or p.is_symlink():
                continue
            size = p.stat().st_size
            if f.endswith(".py"):
                if top_dir in ("logs", "planning") or _SKIP_CODE.search(f):
                    continue
                code.append({"path": rel, "text": _read(p, 400_000), "mtime": p.stat().st_mtime})
            elif top_dir == "reports" or (top_dir == "logs" and f.endswith("_report.md")):
                b["reports"].append({"path": rel, "text": _read(p, 60_000), "mtime": p.stat().st_mtime})
            elif top_dir in _ENGINE_DIRS or rel in at_top:
                continue
            elif _excluded(rel, patterns):
                b["excluded"].append(rel)
            elif f.endswith(_TEXT_OUT) and size <= 20_000:
                b["outputs"].append({"path": rel, "text": _read(p, 20_000), "mtime": p.stat().st_mtime})
            else:
                b["other"].append(f"{rel} ({size} bytes)")
    b["code"] = _order_code(code)
    b["outputs"].sort(key=lambda o: -o["mtime"])
    b["reports"].sort(key=lambda r: -r["mtime"])
    return b


# ── the prompt: what is shown whole, what is cut, what is left out ───────


def _fit(files: list, allowance: int, cap: int, head: float = 2 / 3) -> tuple:
    """(text, rows): `files` ([{"path", "text"}], the most important first) in at most `allowance` characters. Every
    file gets the same number of characters, the largest that fits and at most `cap`; a longer file is cut in its
    middle, with the cut marked (`_cut`). When even `_FILE_MIN` characters each do not fit, the last files are left
    out and a closing line names them. `rows` holds one {"path", "chars", "shown"} per file, `shown` 0 for a file
    that is left out."""
    rows = [{"path": f["path"], "chars": len(f["text"]), "shown": 0} for f in files]

    def cost(c, k):
        return sum(len(f["path"]) + 12 + min(len(f["text"]), c) for f in files[:k])

    k, c, closing = len(files), cap, 0
    if cost(cap, k) > allowance:
        low = min(cap, _FILE_MIN)
        while k and cost(low, k) + (260 if k < len(files) else 0) > allowance:
            k -= 1
        if not k and allowance < 260:
            return "", rows
        closing = 260 if k < len(files) else 0
        lo, hi = low, cap
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if cost(mid, k) + closing <= allowance else (lo, mid - 1)
        c = lo
    parts = []
    for f, row in zip(files[:k], rows):
        body = _cut(f["text"], c, head)
        row["shown"] = len(f["text"]) if len(f["text"]) <= c else max(c - 40, 0)
        parts.append(f"=== {f['path']} ===\n{body}")
    text = "\n\n".join(parts)
    if closing:
        names = "; ".join(f["path"] for f in files[k:])
        names = names if len(names) <= 190 else names[:187] + "..."
        text += ("\n\n" if text else "") + f"[{len(files) - k} more file(s) not shown for space: {names}]"
    return text, rows


def _cut_passages(text: str, n: int) -> tuple:
    """(text, omitted): a long text in at most `n` characters, cut where it is long rather than in its middle.
    Its passages are the pieces between blank lines. First the long ones are shortened to their beginning, all to
    the same length and none below `_PASSAGE_MIN`, each with a line that counts what it lost. When that is not
    enough, whole passages are left out of the middle, the first two thirds and the last third of the room being
    kept, with one line that counts them. `omitted` is the number of characters of `text` not shown."""
    if len(text) <= n:
        return text, 0
    pieces = re.split(r"(\n[ \t]*\n\s*)", text)             # passages at the even places, their separators between

    def shortened(level):
        out, lost = [], 0
        for i, piece in enumerate(pieces):
            if i % 2 == 0 and len(piece) > level + 80:
                end = piece.rfind("\n", level // 2, level)
                end = level if end < 0 else end
                lost += len(piece) - end
                piece = piece[:end] + f"\n[... {len(piece) - end} characters of this passage are not shown ...]"
            out.append(piece)
        return out, lost

    longest = max(len(x) for x in pieces[::2])
    lo, hi = _PASSAGE_MIN, max(longest, _PASSAGE_MIN)
    if sum(len(x) for x in shortened(lo)[0]) <= n:
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if sum(len(x) for x in shortened(mid)[0]) <= n else (lo, mid - 1)
        out, lost = shortened(lo)
        return "".join(out), lost
    out, lost = shortened(_PASSAGE_MIN)
    room = n - 110
    first, used = 0, 0                                      # the passages kept from the start: out[:first]
    while first < len(out) and used + len(out[first]) <= room * 2 // 3:
        used += len(out[first])
        first += 1
    last = len(out)                                         # and from the end: out[last:]
    while last > first and used + len(out[last - 1]) <= room:
        used += len(out[last - 1])
        last -= 1
    if first == 0 and last == len(out):                     # one passage longer than the room: cut as plain text
        return _cut(text, n), len(text) - max(n - 40, 0)
    left_out = sum(len(x) for x in pieces[first:last])
    lost = sum(len(a) - len(b) for a, b in zip(pieces[:first] + pieces[last:], out[:first] + out[last:]))
    passages = sum(1 for i in range(first, last) if i % 2 == 0)
    mark = f"\n\n[... {left_out} characters of the task text are not shown here: {passages} passage(s) ...]\n\n"
    return "".join(out[:first]).rstrip() + mark + "".join(out[last:]).lstrip(), lost + left_out


def _cut_task(b: dict, n: int) -> tuple:
    """(text, info) of the TASK section in at most `n` characters. The instructions the caller gave with the task
    are short and are kept (at most a quarter of the room); the task itself is cut by `_cut_passages`."""
    full = b["task"]
    if len(full) <= n:
        return full, {"shown": len(full), "omitted": 0, "chars": len(full)}
    main, extra = b.get("task_main", full), b.get("task_extra", "")
    tail = _TASK_EXTRA + _cut(extra, max(n // 4, 80)) if extra else ""
    text, lost = _cut_passages(main, max(n - len(tail), 0))
    text += tail
    if len(text) > n:
        text = _cut(full, n)
    return text, {"shown": len(text), "omitted": max(len(full) - len(text), lost), "chars": len(full)}


def _boundary(lines: list, k: int, level: int) -> bool:
    """Whether a cut may be made before line `k` (0-based). Level 0: where a statement of the outermost level
    begins after a blank line, or a function or a class of that level begins. Level 1: after any blank line.
    Level 2: anywhere."""
    if level == 2 or k <= 0 or k >= len(lines):
        return True
    line, before = lines[k], lines[k - 1]
    if level == 1:
        return not before.strip()
    if not line.strip() or line[0] in " \t)]}" or before.lstrip().startswith("@") or _CONTINUES.match(line):
        return False
    return not before.strip() or bool(_DEFINITION.match(line)) or line.startswith("@")


def _cut_code(text: str, n: int) -> tuple:
    """(numbered text, omitted): one script with its line numbers in at most `n` characters. Whole when it fits.
    Else its beginning (three fifths of the room) and its end are kept and one run of lines between them is left
    out, replaced by a line that names it; `omitted` is [[first, last]] of that run, 1-based ([] for a whole
    script, the whole script when `n` has no room for any of it). The run starts and ends where a function, a class
    or a block after a blank line begins, when such a place uses at least half of the room; else after a blank
    line; else at any line."""
    lines = text.splitlines()
    w = len(str(len(lines)))
    numbered = [f"{i + 1:>{w}}| {line}" for i, line in enumerate(lines)]
    upto = [0]                                              # upto[k]: the characters of the first k lines
    for x in numbered:
        upto.append(upto[-1] + len(x) + 1)
    if upto[-1] - 1 <= n:
        return "\n".join(numbered), []
    room = n - 80 - 2 * w
    if room < 120:
        return "", [[1, len(lines)]] if lines else []

    def best(target, sizes):
        """The cut that uses most of `target`, of the first level at which one uses half of it."""
        choice = None
        for level in (0, 1, 2):
            fitting = [(size, k) for k, size in sizes if size <= target and _boundary(lines, k, level)]
            choice = max(fitting) if fitting else choice
            if choice and choice[0] >= target / 2:
                break
        return choice[1] if choice else None

    total = upto[-1]
    h = best(room * 3 // 5, [(k, upto[k]) for k in range(1, len(lines))]) or 0
    t = best(room - upto[h], [(k, total - upto[k]) for k in range(h + 1, len(lines))])
    t = len(lines) if t is None else t
    mark = f"{'':>{w}}| ...[lines {h + 1}-{t} of this script are not shown]..."
    return "\n".join(numbered[:h] + [mark] + numbered[t:]), [[h + 1, t]]


def _render_code(files: list, allowance: int) -> tuple:
    """(text, info) of the scripts a review must read (`_order_code`: the steps' scripts and what they use) in at
    most `allowance` characters. The text opens with a line that says the scripts are whole, or with the list of
    the line ranges that are not shown and the functions and classes that begin in them. When the scripts do not
    fit, every script gets the same room and the shorter ones stay whole (`_cut_code` cuts the others).
    `info`: {"shown", "omitted" (characters, with line numbers), "whole", "files": [{"path", "role", "lines",
    "chars", "shown", "omitted_lines"}]}."""
    if not files:
        return "(no code)", {"shown": 0, "omitted": 0, "whole": True, "files": []}
    whole = [number_lines(c["text"]) for c in files]
    rows = [{"path": c["path"], "role": c.get("role", "script"), "lines": len(c["text"].splitlines()),
             "chars": len(x), "shown": len(x), "omitted_lines": []} for c, x in zip(files, whole)]

    def assemble(bodies, opening):
        return opening + "\n\n" + "\n\n".join(f"=== {c['path']} ===\n{x}" for c, x in zip(files, bodies))

    listing = "; ".join(f"{r['path']} ({r['lines']} lines)" for r in rows)
    text = assemble(whole, f"[Every script of this section is shown whole: {listing}]")
    if len(text) <= allowance:
        return text, {"shown": sum(r["chars"] for r in rows), "omitted": 0, "whole": True, "files": rows}
    frame = sum(len(c["path"]) + 24 for c in files)
    opening_room = 400 + 300 * len(files)
    room = max(allowance - frame - opening_room, 0)
    lo, hi = 0, max(r["chars"] for r in rows)
    while lo < hi:                                          # the same room for every script, the largest that fits
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if sum(min(r["chars"], mid) for r in rows) <= room else (lo, mid - 1)
    bodies, cut_lines = [], []
    for c, r in zip(files, rows):
        body, omitted = _cut_code(c["text"], lo)
        bodies.append(body or "(not shown)")
        r["shown"], r["omitted_lines"] = len(body), omitted
        if omitted:
            src = c["text"].splitlines()
            names = [m.group(1) for a, z in omitted for line in src[a - 1:z] for m in [_DEFINITION.match(line)] if m]
            named = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
            ranges = ", ".join(f"{a}-{z}" for a, z in omitted)
            line = f"- {c['path']}: lines {ranges} of {r['lines']}"
            cut_lines.append(line + (f" (functions and classes that begin in them: {named})" if names else ""))
            cut_lines[-1] = cut_lines[-1] if len(cut_lines[-1]) <= 290 else cut_lines[-1][:286] + "...)"
    shown_whole = "; ".join(f"{r['path']} ({r['lines']} lines)" for r in rows if not r["omitted_lines"])
    opening = ("[NOT ALL OF THE CODE IS SHOWN. Lines that are not shown:\n" + "\n".join(cut_lines) + "\n"
               + (f"Shown whole: {shown_whole[:200]}\n" if shown_whole else "")
               + "You have not read these lines: name under `not_seen` every range a check of yours needed.]")
    info = {"shown": sum(r["shown"] for r in rows), "omitted": sum(r["chars"] - r["shown"] for r in rows),
            "whole": False, "files": rows}
    return assemble(bodies, opening), info


def _other_scripts(files: list, allowance: int) -> tuple:
    """(text, info) of the scripts that no step ran: whole, with line numbers, as many as fit, the newest first;
    the others are named. A script of this kind is never shown in part."""
    rows, parts, used = [], [], 80
    for c in files:
        text = number_lines(c["text"])
        cost = len(text) + len(c["path"]) + 12
        show = used + cost + 260 <= allowance
        rows.append({"path": c["path"], "chars": len(text), "shown": len(text) if show else 0})
        if show:
            parts.append(f"=== {c['path']} ===\n{text}")
            used += cost
    out = ""
    if parts:
        out = "\n\n--- scripts in the run directory that no step ran, shown whole ---\n\n" + "\n\n".join(parts)
    hidden = [r for r in rows if not r["shown"]]
    if hidden and allowance >= 340:
        names = "; ".join(f"{r['path']} ({r['chars']} characters)" for r in hidden)
        names = names if len(names) <= 190 else names[:187] + "..."
        out += f"\n\n[{len(hidden)} script(s) that no step ran are not shown for space: {names}]"
    return out, {"shown": sum(r["shown"] for r in rows), "omitted": sum(r["chars"] - r["shown"] for r in rows),
                 "files": rows}


def _loops(rows: list, allowance: int) -> tuple:
    """(text, info) of the loop transcripts in at most `allowance` characters: with long commands and outputs
    clipped at the first of `_LEVELS` that fits, else the end of the most clipped one after a line that counts what
    comes before it."""
    full = None
    text = ""
    for level, (max_in, max_out) in enumerate(_LEVELS):
        text = "\n\n".join(x for _, x in _loop_items(rows, max_in, max_out))
        full = len(text) if full is None else full
        if len(text) <= allowance:
            return text, {"shown": len(text), "omitted": full - len(text), "level": level, "cut": False}
    if allowance < 200:
        return "", {"shown": 0, "omitted": full, "level": len(_LEVELS) - 1, "cut": True}
    keep = allowance - 80
    out = f"[the first {len(text) - keep} characters of the transcript are not shown]\n" + text[len(text) - keep:]
    return out, {"shown": keep, "omitted": full - keep, "level": len(_LEVELS) - 1, "cut": True}


def _followup(previous: Optional[dict], allowance: int) -> tuple:
    """(text, info) of the section of a review that follows a fix: the previous round's findings, whole, and the
    delivered files as they were before the fix, fitted in what `allowance` leaves (`_fit`). ("", None) for a
    first review."""
    if not previous or not previous.get("findings"):
        return "", None
    findings = "\n".join(format_findings(previous["findings"]))
    frame = len(WORKFLOW_YAML["review_followup"].format(findings=findings, before=""))
    files = [{"path": p, "text": str(t)} for p, t in (previous.get("delivered") or {}).items()]
    before, rows = _fit(files, max(allowance - frame - 40, 0), 8000)
    none = f"(not shown for space: {len(files)} file(s))" if files else "(no delivered file was recorded)"
    text = WORKFLOW_YAML["review_followup"].format(findings=findings, before=before or none)
    return text, {"shown": len(text), "omitted": sum(r["chars"] - r["shown"] for r in rows), "files": rows}


def render_followup(previous: Optional[dict]) -> str:
    """The section of a review that follows a fix: the previous round's findings and the delivered files as they were
    before the fix (`previous`: {"findings": [...], "delivered": {path: text}}). "" for a first review."""
    return _followup(previous, 10 ** 9)[0]


def _state_of(rows: list, what: str) -> str:
    """One line of the list of the parts, for files: whole, or which are cut and which are not shown."""
    if not rows:
        return "none."
    cut = [f"{r['path']} ({r['shown']} of {r['chars']} characters)" for r in rows if 0 < r["shown"] < r["chars"]]
    hidden = [r["path"] for r in rows if not r["shown"] and r["chars"]]
    if not cut and not hidden:
        return f"whole ({len(rows)} {what})."

    def some(names):
        return "; ".join(names[:6]) + (f"; and {len(names) - 6} more" if len(names) > 6 else "")

    return ((f"cut where marked: {some(cut)}. " if cut else "") + (f"Not shown: {some(hidden)}. " if hidden else "")
            + (f"The other {len(rows) - len(cut) - len(hidden)} whole." if len(rows) > len(cut) + len(hidden) else "")
            ).strip()


def _notice(b: dict, info: dict, limit: int = _NOTICE_MAX) -> str:
    """The list of the parts of a prompt, for the reviewer: which are whole, which are cut and where, which files
    are not shown and why. At most `limit` characters."""
    task, code, loops = info["task"], info["code"], info["transcript"]
    lines = ["- TASK: whole." if not task["omitted"] else
             f"- TASK: cut. {task['omitted']} of its {task['chars']} characters are not shown; "
             "each cut is marked where it was made."]
    cut = [f"{r['path']} lines " + ", ".join(f"{a}-{z}" for a, z in r["omitted_lines"]) + f" of {r['lines']}"
           for r in code["files"] if r["omitted_lines"]]
    if not code["files"]:
        lines.append("- CODE: no script was found.")
    elif not cut:
        lines.append(f"- CODE: whole. Every line of the {len(code['files'])} script(s) is shown.")
    else:
        lines.append("- CODE: NOT WHOLE. Not shown: " + "; ".join(cut[:8])
                     + (f"; and {len(cut) - 8} more" if len(cut) > 8 else "")
                     + ". The CODE section lists these ranges again.")
    hidden = [r["path"] for r in info["other_scripts"]["files"] if not r["shown"]]
    if hidden:
        lines.append("- Scripts that no step ran, not shown: " + "; ".join(hidden[:6])
                     + (f"; and {len(hidden) - 6} more" if len(hidden) > 6 else "") + ".")
    if not loops["shown"] and not loops["omitted"]:
        tr = "no transcript of the work was recorded."
    elif not loops["shown"]:
        tr = f"not shown ({loops['omitted']} characters)."
    elif loops["cut"]:
        tr = (f"cut. Its beginning ({loops['omitted']} characters) is not shown, and long commands and long outputs "
              "are shortened where marked.")
    else:
        tr = "every call is shown; long commands and long outputs are shortened where marked."
    lines.append("- TRANSCRIPT: " + tr + " Output of the final run of each step's script: "
                 + _state_of(info["run_logs"]["files"], "log(s)"))
    lines.append("- SMALL OUTPUT FILES: " + _state_of(info["outputs"]["files"], "file(s)"))
    lines.append("- ENGINEERS' ACCOUNTS AND REPORTS: " + _state_of(info["reports"]["files"], "file(s)"))
    lines.append("- DELIVERED FILES: " + _state_of(info["delivered"]["files"], "file(s)"))
    if b.get("task_copies"):
        lines.append("- Not among the delivered files, because their content is the task text shown under TASK: "
                     + "; ".join(b["task_copies"][:8]) + ".")
    if info["inputs"]["files"]:
        lines.append("- INPUT FILES (in the run directory before the work began and unchanged since; not "
                     "deliverables): " + _state_of(info["inputs"]["files"], "file(s)"))
    if b.get("excluded"):
        lines.append("- Left out by the caller's setting, not shown: " + "; ".join(b["excluded"][:8])
                     + (f"; and {len(b['excluded']) - 8} more" if len(b["excluded"]) > 8 else "") + ".")
    if info.get("previous_round"):
        lines.append("- THE PREVIOUS REVIEW ROUND, delivered files before the change: "
                     + _state_of(info["previous_round"]["files"], "file(s)"))
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit - 60] + "\n[... the list is longer than shown]"


def build(b: dict, budget: int = BUDGET["small"], max_findings: int = MAX_FINDINGS,
          previous: Optional[dict] = None) -> tuple:
    """(prompt, shown): the reviewer's prompt within `budget` characters, and the record of what it shows.

    The scripts of the steps, and the scripts those use, are placed first and whole (`_order_code`). Every other
    part starts at the size it would like and gives up space in this order, each down to a floor before the next
    one is touched, and all of them down to a second, lower floor before a line of code is left out:
    1. the files that were in the run directory before the work began (to nothing);
    2. the scripts that no step ran, the small output files and the loop transcripts (to nothing);
    3. the output of the final run of each step's script (the floor keeps its end);
    4. the task (`_cut_task`: its long passages first; the floor keeps the statement);
    5. the section of the previous round, the delivered files, and the engineers' accounts and reports.
    Only then is the code cut (`_render_code`), and the prompt says which lines are missing.

    `shown`: {"budget_chars", "chars", "code_whole", "omitted_code": [{"path", "lines": [[first, last]],
    "of_lines"}], "parts": {name: {"shown", "omitted", ...}}, "not_delivered": {"task_copies", "inputs",
    "excluded"}}, and, when code was cut, "whole_code_needs_chars": a budget that shows all of it. `shown` and
    `omitted` of a part are characters of the part as it would be shown whole."""
    head = WORKFLOW_YAML["review"].format(max=max_findings)
    big = 10 ** 9
    step_code = [c for c in b["code"] if c.get("role") != "other"]
    spare_code = [c for c in b["code"] if c.get("role") == "other"]
    rows = _loop_rows(b["work_dir"])
    logs = _run_logs(b["work_dir"])
    other = "; ".join(b["other"][:60]) or "none"
    reports = b["reports"][:8]

    def share(x):
        return int(budget * x)

    # name: (how it is rendered in a number of characters, the size it would like, its two floors)
    parts = {
        "inputs": (lambda a: _fit(b.get("inputs") or [], min(a, share(0.15)), 8000), big, 0, 0),
        "other_scripts": (lambda a: _other_scripts(spare_code, a), big, 0, 0),
        "outputs": (lambda a: _fit(b["outputs"], min(a, share(0.2)), 3000), big, 0, 0),
        "transcript": (lambda a: _loops(rows, a), big, 0, 0),
        "run_logs": (lambda a: _fit(logs, min(a, share(0.2)), 6000, head=1 / 4), big, share(0.04), share(0.015)),
        "task": (lambda a: _cut_task(b, a), big, share(0.2), share(0.08)),
        "previous_round": (lambda a: _followup(previous, min(a, share(0.25))), big, share(0.08), share(0.04)),
        "delivered": (lambda a: _fit(b["delivered"], min(a, share(0.3)), 8000), big, share(0.08), share(0.03)),
        "reports": (lambda a: _fit(reports, min(a, share(0.15)), 6000), big, share(0.05), share(0.02)),
        "code": (lambda a: _render_code(step_code, a), big, 0, 0),
    }
    liked = {name: fn(like) for name, (fn, like, _, _) in parts.items()}

    def allocate(notice_room):
        """(texts, info, the budget that would hold all of the code) with `notice_room` characters kept for the
        list of the parts."""
        texts = {name: x[0] for name, x in liked.items()}
        info = {name: x[1] for name, x in liked.items()}
        fixed = len(head) + notice_room + _FRAME + len(other)
        # The second floors of the other parts take at most 0.185 of a budget: this one holds them and the code.
        enough = int((fixed + len(texts["code"])) / 0.8) + 1

        def over():
            return fixed + sum(len(x) for x in texts.values()) - budget

        for floor in (2, 3):
            for name in parts:
                if name == "code" or over() <= 0:
                    continue
                now = len(texts[name])
                target = max(min(now, parts[name][floor]), now - over())
                if target < now:
                    texts[name], info[name] = parts[name][0](target)
        if over() > 0:
            texts["code"], info["code"] = parts["code"][0](max(len(texts["code"]) - over(), 0))
        for name in ("inputs", "outputs", "run_logs", "delivered", "reports"):
            files = info[name]
            info[name] = {"shown": sum(r["shown"] for r in files),
                          "omitted": sum(r["chars"] - r["shown"] for r in files), "files": files}
        info["instructions"] = {"shown": len(head), "omitted": 0}
        return texts, info, enough

    texts, info, enough = allocate(_NOTICE_MAX)
    notice = _notice(b, info)
    if any(texts[name] != liked[name][0] for name in parts) and len(notice) + 400 < _NOTICE_MAX:
        # Something gave up space while the list of the parts is shorter than the room kept for it: once more,
        # with the room the list takes.
        texts, info, enough = allocate(len(notice) + 400)
        notice = _notice(b, info, len(notice) + 400)
    tr = "\n\n".join(x for x in (texts["transcript"], texts["run_logs"]) if x)
    prompt = (f"{head}\n\n##### WHAT THIS PROMPT SHOWS #####\n{notice}\n\n##### TASK #####\n{texts['task']}\n\n"
              f"##### CODE (line numbers added) #####\n{texts['code']}{texts['other_scripts']}\n\n"
              f"##### TRANSCRIPT: what was run and what was printed #####\n{tr or '(none)'}\n\n"
              f"##### SMALL OUTPUT FILES #####\n{texts['outputs'] or 'none'}\n\n"
              f"##### OTHER FILES (not shown) #####\n{other}\n\n"
              f"##### ENGINEERS' ACCOUNTS AND REPORTS #####\n{texts['reports'] or '(none)'}\n\n"
              f"##### DELIVERED FILES #####\n{texts['delivered'] or '(none)'}\n"
              + (f"\n##### INPUT FILES (in the run directory before the work began; not deliverables) #####\n"
                 f"{texts['inputs']}\n" if texts["inputs"] else "")
              + (f"\n{texts['previous_round']}\n" if texts["previous_round"] else ""))
    if info["previous_round"] is None:
        del info["previous_round"]
    shown = {"budget_chars": budget, "chars": len(prompt), "code_whole": info["code"]["whole"],
             "omitted_code": [{"path": r["path"], "lines": r["omitted_lines"], "of_lines": r["lines"]}
                              for r in info["code"]["files"] if r["omitted_lines"]],
             "parts": info,
             "not_delivered": {"task_copies": list(b.get("task_copies") or []),
                               "inputs": [f["path"] for f in b.get("inputs") or []],
                               "excluded": list(b.get("excluded") or [])}}
    if not shown["code_whole"]:
        shown["whole_code_needs_chars"] = enough
    return prompt, shown


def render(b: dict, budget: int = BUDGET["small"], max_findings: int = MAX_FINDINGS,
           previous: Optional[dict] = None) -> str:
    """The reviewer's prompt within `budget` characters (`build`)."""
    return build(b, budget, max_findings, previous)[0]


_KEY = re.compile(r"""["'](verdict|findings)["']\s*:""", re.I)
# What makes braces read like an object: a quote (straight or typographic, single or double), a colon or an equals
# sign between them. A formula, a set of numbers and a placeholder hold none of these.
_OBJECT_SIGN = re.compile("[\"':=\u2018-\u201f\u00ab\u00bb\uff02\uff07\uff1a\uff1d]")
_LAST_OBJECT_SIGN = re.compile("(?s).*" + _OBJECT_SIGN.pattern)
_BRACE = re.compile("[{}]")
# How far from a brace without a partner a sign still counts, in characters; further on its line it counts too.
_LONE_BRACE_REACH = 200
# A backspace, a form feed or a carriage return written as an escape before a letter: a command, a path or a pattern
# whose backslash was not doubled, not a control character the reviewer meant.
_ESCAPE_NOT_MEANT = re.compile(r"(?<!\\)(?:\\\\)*\\[bfr][A-Za-z]")
_STRING_PART = re.compile(r'[^"\\]*')
_ENTRY_KEYS = ("title", "class", "evidence", "affected_outputs", "action")
# Opening braces that start no JSON object, beyond which a reply is not searched further (the search stays short on
# a reply made of braces), and second readings (`_Objects`) that may fail before no other is tried.
_MAX_FRAGMENTS = 2000
_MAX_AS_WRITTEN = 20


def _key(k) -> str:
    """A key as it is compared: without the spaces around it, in lower case."""
    return str(k).strip().lower()


def _string_as_written(s: str, end: int, strict: bool = True) -> tuple:
    """`json.decoder.scanstring` for the second reading of an object: the string whose opening quote is at
    `end - 1`, as it is written. A backslash-quote is a quote; every other backslash stays in the text with the
    character after it."""
    out, begin = [], end - 1
    while True:
        m = _STRING_PART.match(s, end)
        out.append(m.group())
        end = m.end()
        if s[end:end + 1] == '"':
            return "".join(out), end + 1
        pair = s[end:end + 2]                           # a backslash and the character after it
        if len(pair) < 2:
            raise json.JSONDecodeError("Unterminated string starting at", s, begin)
        out.append('"' if pair == '\\"' else pair)
        end += 2


class _Objects:
    """Reads the JSON object that starts at an opening brace, with the pairs of its outermost level in the order
    written, so a repeated key is seen (a dict keeps the last value only).

    An object is read as JSON, with line breaks allowed inside strings. It is read a second time with its strings
    taken as written (`_string_as_written`) when a backslash in it starts no JSON escape, or starts one no reviewer
    means (`_ESCAPE_NOT_MEANT`): a formula, a path or a pattern whose backslashes were not doubled then stays as
    the reviewer wrote it, and so does every other backslash of that object."""

    def __init__(self):
        self._pairs: list = []
        self._json = json.JSONDecoder(strict=False, object_pairs_hook=self._keep)
        self._written = json.JSONDecoder(strict=False, object_pairs_hook=self._keep)
        self._written.parse_string = _string_as_written
        self._written.scan_once = json.scanner.py_make_scanner(self._written)
        self._left = _MAX_AS_WRITTEN

    def _keep(self, pairs: list) -> dict:
        self._pairs = pairs             # the outermost object is the last one to be completed
        return dict(pairs)

    def at(self, text: str, i: int) -> tuple:
        """(pairs, end) of the object that starts at `text[i]`; ValueError or RecursionError when there is none."""
        try:
            _, end = self._json.raw_decode(text, i)
        except ValueError as e:
            if "escape" not in str(e) or self._left <= 0:
                raise
            try:
                _, end = self._written.raw_decode(text, i)
            except (ValueError, RecursionError):
                self._left -= 1
                raise e from None
            return self._pairs, end
        pairs = self._pairs
        if text.find("\\", i, end) >= 0 and _ESCAPE_NOT_MEANT.search(text, i, end):
            try:
                _, end = self._written.raw_decode(text, i)
                pairs = self._pairs
            except (ValueError, RecursionError):
                pass
        return pairs, end


def _entry(x):
    """An entry of a findings list, the keys of a finding in lower case (`Title` is `title`)."""
    if not isinstance(x, dict):
        return x
    return {(_key(k) if _key(k) in _ENTRY_KEYS else k): v for k, v in x.items()}


# An entry of `not_seen` that names nothing.
_NOTHING = re.compile(r"(none|nothing|n/?a|no (part|file|line)s?)?[\s.!-]*", re.I)
_NOT_SEEN_MAX = 20


def _not_seen(values: list, strict: bool):
    """The entries of a block's `not_seen`, each a part the reviewer needed and was not shown: at most
    `_NOT_SEEN_MAX` texts of at most 500 characters, without those that name nothing (`_NOTHING`). `values` are
    the values of every `not_seen` key of the block. With `strict` (an ok block) the answer is None unless there is
    at most one such key and its value is a list of texts: a note, a count or an object there could carry what the
    findings list is for. Otherwise a text counts as a list of one, and an entry that is no text is kept as JSON."""
    if strict and (len(values) > 1 or any(not isinstance(v, list) or any(not isinstance(x, str) for x in v)
                                         for v in values)):
        return None
    out = []
    for v in values:
        for x in (v if isinstance(v, list) else [v] if isinstance(v, str) else []):
            x = (x if isinstance(x, str) else json.dumps(x, default=str)).strip()[:500]
            if x and not _NOTHING.fullmatch(x) and x not in out:
                out.append(x)
    return out[:_NOT_SEEN_MAX]


def _read_block(pairs: list) -> tuple:
    """(verdict, findings, malformed, why, not_seen) of one JSON object that names `verdict` or `findings`, from
    the pairs of its outermost level. Keys are compared without regard to case.

    - Its findings are the entries of every `findings` list it holds: with the key repeated, of all of them.
    - An entry is a usable finding when it is an object with a title and evidence. An entry whose whole `action`
      asks for nothing (`NO_ACTION`) is a check that passed and is left out. Any other entry is malformed.
    - With a usable finding the verdict is "findings", whatever the block calls itself; the malformed entries are
      counted and at most `MAX_FINDINGS` findings are kept.
    - The verdict is "ok" only for the keys `verdict` and `findings`, each once, with the stated verdict "ok" and
      an empty list, and beside them at most `not_seen`, once, a list of texts. Any other key could carry what
      the findings list should hold (a second list, a note, a count), and none is asked for.
    - `not_seen` is what the reviewer says it needed and was not shown (`_not_seen`). It never changes the
      verdict; an ok with a `not_seen` that is not empty is an ok of a partial review, which the caller records.
    - Anything else is a block that cannot be used: verdict None, and `why` says what is wrong with it. So is a
      block that states two different verdicts."""
    keys = [_key(k) for k, _ in pairs]
    verdicts = {str(v or "").strip().lower() for k, v in pairs if _key(k) == "verdict"}
    if len(verdicts) > 1:
        return None, [], 0, "its findings block states `verdict` more than once, with different values", []
    stated = "".join(verdicts)
    lists = [v for k, v in pairs if _key(k) == "findings" and isinstance(v, list)]
    if not lists:
        return None, [], 0, "its findings block holds no `findings` list", []
    unseen = [v for k, v in pairs if _key(k) == "not_seen"]
    raw = [_entry(x) for one in lists for x in one]
    usable, malformed = [], 0
    for x in raw:
        if isinstance(x, dict) and NO_ACTION.fullmatch(str(x.get("action") or "")):
            continue
        if isinstance(x, dict) and str(x.get("title") or "").strip() and str(x.get("evidence") or "").strip():
            if x not in usable:
                usable.append(x)
        else:
            malformed += 1
    if usable:
        return "findings", usable[:MAX_FINDINGS], malformed, "", _not_seen(unseen, strict=False)
    if malformed:
        return None, [], malformed, (f"none of the {len(raw)} entries of its findings list is an object with a "
                                     "`title` and `evidence`"), []
    if stated == "ok" and raw:
        return None, [], 0, "its verdict is ok but its findings list is not empty", []
    if stated == "ok" and len(keys) != len(set(keys)):
        return None, [], 0, "its ok block holds a key more than once", []
    if stated == "ok" and not {"verdict", "findings"} <= set(keys) <= {"verdict", "findings", "not_seen"}:
        return None, [], 0, "its ok block holds a key besides `verdict`, `findings` and `not_seen`", []
    if stated == "ok":
        seen = _not_seen(unseen, strict=True)
        if seen is None:
            return None, [], 0, "the `not_seen` of its ok block is not a list of texts", []
        return "ok", [], 0, "", seen
    if stated == "findings":
        return None, [], 0, "its verdict is findings but its list holds no finding", []
    return None, [], 0, "its findings block states no verdict", []


_OBJECT_BRACES = ("it holds braces outside its ok block that read like another object or a fragment of one: a quote, "
                  "a colon or an equals sign stands between them, or beside a brace that has no partner")


def _object_braces(text: str, stop: int) -> bool:
    """Whether a brace of `text[:stop]`, the text before an ok block, reads like part of an object.

    Braces are paired as written: a closing brace with the nearest opening brace before it that is still open.
    - A pair reads like an object when a sign (`_OBJECT_SIGN`) stands between its braces, at any depth: a pair
      around such a pair is one too. A pair without a sign is a formula's argument, a set, a placeholder or `{}`,
      and is passed over.
    - A brace without a partner reads like the fragment of an object when a sign stands on its open side (after an
      opening brace, before a closing one) within `_LONE_BRACE_REACH` characters of it, or further on its line."""
    opened: list = []                   # [position, first sign after it or None] of each opening brace still open
    sign, line_ends, seen, prev = -1, False, 0, 0
    for m in _BRACE.finditer(text, 0, stop):
        p = m.start()
        if opened and opened[-1][1] is None:
            inside = _OBJECT_SIGN.search(text, prev, p)
            opened[-1][1] = inside.start() if inside else None
        prev = p + 1
        if text[p] == "{":
            opened.append([p, None])
        elif opened:
            if opened.pop()[1] is not None:
                return True
        else:
            # A closing brace without a partner. Every pair before it is without a sign, so the last sign of
            # `text[:p]` is outside them: `sign`, with `line_ends` saying whether a line ends between the two.
            last = _LAST_OBJECT_SIGN.match(text, seen, p) if p > seen else None
            if last:
                sign, line_ends, seen = last.end() - 1, False, last.end()
            if sign >= 0 and not line_ends:
                line_ends = text.find("\n", seen, p) >= 0
            seen = p
            if sign >= 0 and (p - sign <= _LONE_BRACE_REACH or not line_ends):
                return True
    if opened and opened[-1][1] is None:
        inside = _OBJECT_SIGN.search(text, prev, stop)
        opened[-1][1] = inside.start() if inside else None
    # The opening braces left open, last first: `sign` is the first sign after the brace at hand.
    sign, line_ends, seen = -1, False, 0
    for p, first in reversed(opened):
        if first is not None:
            sign, line_ends, seen = first, False, first
        if sign < 0:
            continue
        if not line_ends:
            line_ends = text.find("\n", p + 1, seen) >= 0
        seen = p + 1
        if sign - p <= _LONE_BRACE_REACH or not line_ends:
            return True
    return False


def read_reply(text: str) -> tuple:
    """(parsed, why): what a review's reply says. `parsed` is {"verdict": "ok" or "findings", "findings": [...],
    "malformed_entries": n}, with "not_seen": [...] when the block names parts the reviewer was not shown, or None
    for a reply that cannot be used, and `why` then says what is wrong with it.

    Every opening brace of the reply is tried as the start of a JSON object (`_Objects`); one that starts none is
    a fragment, and an object inside another is part of it. The findings blocks are the objects that name
    `verdict` or `findings`, in any case, fenced or not, in order. The reply cannot be used when:
    - it holds no findings block;
    - one of its blocks cannot be used (`_read_block`);
    - a quoted `verdict` or `findings` key stands outside every block (in a fragment, in another object, in the
      text: a block that was cut or is not valid JSON);
    - its blocks disagree, one saying ok and another holding findings;
    - it holds more than `_MAX_FRAGMENTS` fragments.
    Otherwise the last block is the reply's, and its findings are read whatever else the reply holds.

    The verdict "ok" needs more, and none of it depends on which keys a finding might be written with. The block
    ends the reply, with nothing but a closing fence after it. No braces before it read like an object
    (`_object_braces`): no second object whatever its keys, in JSON or in any spelling with a quote, a colon or
    an equals sign between its braces, and no fragment of one. And no list stands around the block. Everything
    short of that is a failed attempt, never "ok".

    What the text before an ok block says in words is not read: prose that lists a problem and then answers ok
    cannot be told from an analysis that weighs a doubt and dismisses it, and a pattern for one phrasing (a line
    `verdict: findings`) misses the next one and fails a clean reply that happens to match it. The prompt asks
    for every such problem in the block."""
    text = text or ""
    objects = _Objects()
    blocks, outside, fragments, kept, pos = [], [], 0, 0, 0
    while True:
        i = text.find("{", pos)
        if i < 0:
            break
        try:
            pairs, end = objects.at(text, i)
        except (ValueError, RecursionError) as e:
            fragments += 1
            if fragments > _MAX_FRAGMENTS:
                return None, f"it holds more than {_MAX_FRAGMENTS} opening braces that start no JSON object"
            # What was read of the fragment is not searched again: an object inside it is part of it.
            pos = max(i + 1, getattr(e, "pos", 0) or 0)
            continue
        if any(_key(k) in ("verdict", "findings") for k, _ in pairs):
            outside.append(text[kept:i])
            blocks.append((_read_block(pairs), i, end))
            kept = end
        pos = end
    outside.append(text[kept:])
    if any(_KEY.search(part) for part in outside):
        return None, "a `verdict` or `findings` key stands outside every JSON object that parses"
    if not blocks:
        return None, "it holds no JSON object with a `findings` list"
    unusable = [block[3] for block, _, _ in blocks if block[0] is None]
    if unusable:
        return None, unusable[-1]
    if len({block[0] for block, _, _ in blocks}) > 1:
        return None, "its findings blocks disagree: one says ok, another holds findings"
    (verdict, findings, malformed, _, unseen), start, end = blocks[-1]
    if verdict == "ok":
        if len(blocks) > 1 or _object_braces(text, start):
            return None, _OBJECT_BRACES
        if text[:start].rstrip().endswith("["):
            return None, "its ok block stands in a list"
        if not re.fullmatch(r"\s*(```)?\s*", text[end:]):
            return None, "text follows its ok block"
    return {"verdict": verdict, "findings": findings, "malformed_entries": malformed,
            **({"not_seen": unseen} if unseen else {})}, ""


def parse(text: str):
    """The findings of a reply (`read_reply`), or None for a reply that cannot be used."""
    return read_reply(text)[0]


def format_findings(findings: list) -> list:
    out = []
    for i, f in enumerate(findings, 1):
        out.append(f"Finding {i}: {str(f.get('title', '')).strip()}. "
                   + " ".join(f"{k}: {str(f.get(k, '')).strip()}." for k in
                              ("class", "evidence", "affected_outputs", "action") if f.get(k)))
    return out


NO_VERDICT = "no_verdict"

# Why an attempt failed (`failure` in its record), and what the second attempt of the same model is told about it.
_WHY = {"empty_reply": "It was empty: the output ran out before the answer began.",
        "cut_at_output_limit": "It stopped at the output limit before the JSON object was complete.",
        "no_findings_block": "It could not be read as the JSON object of the required form",
        "timeout": "It did not arrive in time."}


class _AttemptTimeout(Exception):
    """An attempt that gave no reply within its time."""


def _within(call, seconds: Optional[float]):
    """`call()`, given up after `seconds` (None or 0: no bound): the call runs in a thread of its own, and when the
    time is up `_AttemptTimeout` is raised and the thread is left to end by itself (a daemon thread, so it never
    holds the process open). The caller's context variables reach the call."""
    if not seconds or seconds <= 0:
        return call()
    box: dict = {}
    context = contextvars.copy_context()

    def run():
        try:
            box["value"] = context.run(call)
        except BaseException as e:  # noqa: BLE001 - handed to the caller below
            box["error"] = e

    t = threading.Thread(target=run, name="independent-review-attempt", daemon=True)
    t.start()
    t.join(min(seconds, threading.TIMEOUT_MAX))
    if t.is_alive():
        raise _AttemptTimeout(f"no reply within {seconds:g} s")
    if "error" in box:
        raise box["error"]
    return box["value"]


_DEFAULT_CALL_TIMEOUT_S = 600.0


def _call_timeout(ctx) -> Optional[float]:
    """The seconds one attempt may take; None for no bound (the setting None or 0). `PlanContext` refuses any other
    value that is not a finite number >= 0 when it is built; one that reaches here all the same (set afterwards, or
    another context class) gives the default bound, never an error and never an unbounded attempt."""
    v = getattr(ctx, "review_call_timeout_s", _DEFAULT_CALL_TIMEOUT_S)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        return _DEFAULT_CALL_TIMEOUT_S
    return float(v) or None


def _redact(text) -> str:
    """`text` with every known secret value replaced (`loop_engineer.redact`), for what a review writes to its
    records, to a step outcome or to stderr: the text of an exception and of a model's reply. Never raises: text
    that cannot be redacted is not shown."""
    try:
        from cmbagent_lg.self_debug.loop_engineer import redact

        return redact(str(text))
    except Exception:  # noqa: BLE001
        return "[not shown: it could not be checked for secrets]"


# Inside one attempt, a request that failed for a passing reason (`llms.resend_reason`: a rate limit, a connection
# error, a timeout, a 5xx) is sent again at most this many times.
RESENDS_MAX = 2
# The longest wait a rate-limit response may ask for (its Retry-After) and still be waited out; with a longer one the
# request is not sent again and the attempt fails, so the fallback model is next.
RETRY_AFTER_MAX_S = 120.0
# The shortest pause before a resend, whatever the server asked for.
RESEND_MIN_PAUSE_S = 1.0


def _resend_pause(err, why: str, elapsed: float, timeout_s: Optional[float]) -> tuple:
    """(pause, "") when the request that raised `err` is sent again after `pause` seconds, else (None, why not).
    The pause is `llms.TRANSIENT_RETRY_PAUSE_S`, or, after a rate limit whose response names a wait, that wait
    (at least `RESEND_MIN_PAUSE_S`; none above `RETRY_AFTER_MAX_S` is waited out). No request is sent again in the
    second half of the attempt's time: one that failed late would not have the time to be answered."""
    from cmbagent_lg import llms

    pause = float(llms.TRANSIENT_RETRY_PAUSE_S)
    if why == "rate_limit":
        asked = llms.retry_after_s(err)
        if asked is not None and asked > RETRY_AFTER_MAX_S:
            return None, (f"the server asked for a wait of {asked:.0f} s, more than the {RETRY_AFTER_MAX_S:g} s a "
                          "review waits")
        if asked is not None:
            pause = max(asked, RESEND_MIN_PAUSE_S)
    if timeout_s and elapsed + pause > timeout_s / 2:
        return None, (f"after a pause of {pause:g} s the next request would start in the second half of the "
                      f"attempt's {timeout_s:g} s")
    return pause, ""


def _prompt_chars(ctx, size: str) -> int:
    """`PlanContext.review_prompt_chars_small` or `_large`. `PlanContext` refuses a value that is not an integer
    >= `MIN_PROMPT_CHARS` when it is built; one that reaches here all the same gives the default."""
    v = getattr(ctx, f"review_prompt_chars_{size}", BUDGET[size])
    return BUDGET[size] if isinstance(v, bool) or not isinstance(v, int) or v < MIN_PROMPT_CHARS else v


def prompt_budget(ctx, model_name: Optional[str]) -> dict:
    """The characters a review by `model_name` may be given: {"chars", "budget": "small" or "large",
    "context_tokens"}. The large budget is for a model whose context window (its registry entry's `context_tokens`,
    else `engineer_loop_context_tokens`) is at least `LARGE_WINDOW_TOKENS`."""
    from cmbagent_lg.self_debug.loop_engineer import context_window

    window = context_window(ctx, model_name)
    size = "large" if window >= LARGE_WINDOW_TOKENS else "small"
    return {"chars": _prompt_chars(ctx, size), "budget": size, "context_tokens": window}


def _whole_code(bundle: dict, ctx, model_name: str, used: dict, previous: Optional[dict]) -> dict:
    """For a review whose prompt left out lines of the code: what would show all of it. {"needs_chars": a budget
    that holds all of the code, "with": [{"budget_chars", "how", "model"?}], "note"}. `with` lists the fallback
    model, when its budget is larger and shows every line, and the large budget likewise. Nothing is called: the
    record says what a caller can do. Never raises."""
    options: list = []
    try:
        def whole(chars):
            return build(bundle, chars, previous=previous)[1]["code_whole"]

        fb = fallback_model(ctx, model_name)
        size = prompt_budget(ctx, fb) if fb else None
        if size and size["chars"] > used["budget_chars"] and whole(size["chars"]):
            options.append({"model": fb, "budget_chars": size["chars"], "how": "a review by the fallback model"})
        large = _prompt_chars(ctx, "large")
        if large > used["budget_chars"] and (size is None or large != size["chars"] or not options) and whole(large):
            options.append({"budget_chars": large, "how": "a review model whose context window is at least "
                                                          f"{LARGE_WINDOW_TOKENS} tokens (the large budget)"})
    except Exception:  # noqa: BLE001 - the advice is a record, never a cause of failure
        pass
    needs = used.get("whole_code_needs_chars")
    if options:
        note = "; ".join(f"{o['how']}{' ' + o['model'] if o.get('model') else ''} would be shown every line "
                         f"({o['budget_chars']} characters)" for o in options)
    else:
        note = ("no configured model or budget shows every line"
                + (f": a prompt of about {needs} characters would" if needs else ""))
    return {"needs_chars": needs, "with": options,
            "note": f"the prompt had {used['budget_chars']} characters; {note}"}


def fallback_model(ctx, model_name: str) -> Optional[str]:
    """The model a failed review falls back to: `review_fallback_model`, else the engineer's; None when that is the
    review's own model."""
    fb = getattr(ctx, "review_fallback_model", None) or getattr(ctx, "engineer_model", None)
    return fb if fb and fb != model_name else None


def _attempt(kind: str, model_name: str, prompt: str, timeout_s: Optional[float], no_thinking: bool = False):
    """One attempt of a review: a request to `model_name` under the `reviewer` role, sent again after a passing
    error (`llms.resend_reason`) at most `RESENDS_MAX` times with the pause of `_resend_pause`, the whole given up
    after `timeout_s`. A rate limit or a connection error is sent again here only when the client does not do so
    itself (`llms.client_resends`): a provider's client that does has already waited and resent. Returns
    (record, parsed). The record holds:
    - `kind` ("configured", "thinking_off" or "fallback"), `model`, `seconds`, `requests` (how many were sent);
    - `resends`, when a request was sent again: one {"after": the reason, "error", "at_s", "pause_s"} per resend;
    - `not_resent`, when a passing error ended the attempt: why the request was not sent again;
    - `finish_reason`, `reply_chars`, and the output and reasoning tokens when the reply reports them;
    - `malformed_entries`, when the findings block held entries that are not findings;
    - when it failed, `failure` ("empty_reply", "cut_at_output_limit", "no_findings_block", "timeout" or "error")
      with `detail`, and the end of a reply that could not be used.
    Exception texts and the reply go through `_redact` before anything is kept. `parsed` is the findings block
    (`read_reply`), None for a failed attempt. Never raises."""
    from langchain_core.messages import HumanMessage

    from cmbagent_lg import llms

    rec: dict = {"kind": kind, "model": model_name}
    t0 = time.time()
    # What the attempt's thread writes. It is copied into the record once, when the attempt ends, so a thread that
    # was abandoned at the time bound changes nothing afterwards; `gave_up` tells it to send nothing more.
    live: dict = {"requests": 0, "resends": []}
    gave_up = threading.Event()

    def call():
        client, off = llms.attempt_model(model_name, "reviewer", timeout_s=timeout_s, no_thinking=no_thinking)
        live["thinking_off"] = off
        while True:
            live["requests"] += 1
            try:
                return llms.invoke_once(client, [HumanMessage(prompt)], config={"tags": ["independent_review"]})
            except Exception as e:  # noqa: BLE001 - sent again or raised, below
                why = llms.resend_reason(e)
                if why is None or gave_up.is_set():
                    raise
                if len(live["resends"]) >= RESENDS_MAX:
                    live["not_resent"] = f"it had been sent again {RESENDS_MAX} times"
                    raise
                if why in ("rate_limit", "connection") and llms.client_resends(client):
                    live["not_resent"] = "its client had already sent it again"
                    raise
                pause, stop = _resend_pause(e, why, time.time() - t0, timeout_s)
                if pause is None:
                    live["not_resent"] = stop
                    raise
                error = f"{type(e).__name__}: {_redact(e)[:300]}"
                live["resends"].append({"after": why, "error": error, "at_s": round(time.time() - t0, 1),
                                        "pause_s": round(pause, 1)})
                print(f"[independent_review] {kind} attempt of {model_name}: request {live['requests']} failed "
                      f"({why}: {error}); sending it again in {pause:g} s", file=sys.stderr, flush=True)
                if gave_up.wait(pause):
                    raise

    def note(**fields):
        rec.update(seconds=round(time.time() - t0, 1), requests=live["requests"])
        if live["resends"]:
            rec["resends"] = [dict(r) for r in live["resends"]]
        if live.get("not_resent"):
            rec["not_resent"] = live["not_resent"]
        if no_thinking and "thinking_off" in live:
            rec["thinking_off"] = live["thinking_off"]
        rec.update(fields)

    try:
        msg = _within(call, timeout_s)
    except _AttemptTimeout as e:
        gave_up.set()
        note(failure="timeout", detail=str(e))
        return rec, None
    except Exception as e:  # noqa: BLE001 - any model error (context too long, refused, ...) is a failed attempt
        timed_out = isinstance(e, TimeoutError) or "timeout" in type(e).__name__.lower()
        note(failure="timeout" if timed_out else "error", detail=f"{type(e).__name__}: {_redact(e)[:300]}")
        return rec, None
    text = _redact(llms._msg_text(msg) or "")
    note(finish_reason=llms.finish_reason(msg), reply_chars=len(text), **llms.output_tokens(msg))
    parsed = None
    if not text.strip():
        rec["failure"] = "empty_reply"
    elif llms.cut_at_output_limit(msg):
        rec["failure"] = "cut_at_output_limit"
    else:
        parsed, why = read_reply(text)
        if parsed is None:
            rec.update(failure="no_findings_block", detail=why)
        elif parsed["malformed_entries"]:
            rec["malformed_entries"] = parsed["malformed_entries"]
    if rec.get("failure") and text.strip():
        rec["reply"] = text[-4000:]
    rec["_text"] = text
    return rec, parsed


def _same_model_again(first: dict, model_name: str) -> bool:
    """Whether the review model gets its second attempt. After a reply that could not be used, yes. After no reply in
    time, only when the registry can turn its thinking off: the same request would take as long again. After an
    error of the call (refused, or failed after its resends), no: the next attempt belongs to another model."""
    if first.get("failure") in ("empty_reply", "cut_at_output_limit", "no_findings_block"):
        return True
    if first.get("failure") != "timeout":
        return False
    try:
        from cmbagent_lg.llms import no_thinking_fields

        return bool(no_thinking_fields(model_name))
    except Exception:  # noqa: BLE001 - a registry problem is not a reason to skip the fallback
        return False


def review_once(work_dir, ctx, model_name: Optional[str] = None, previous: Optional[dict] = None) -> dict:
    """One review: collect, render (with the previous round's findings and delivered files when it follows a fix),
    then up to three attempts, stopping at the first reply that can be used (`read_reply`):

    1. "configured": the review model;
    2. "thinking_off": the same model with the registry's `no_thinking` fields (when it has them) and the
       `review_retry` instruction, to reply with the findings block alone (`_same_model_again` says when);
    3. "fallback": `fallback_model`, with the prompt rendered for its context window.

    The record: `model` (the review model), `verdict` ("ok", "findings", or "no_verdict" when every attempt failed),
    `findings`, `malformed_entries` (entries of the findings block that were not findings, when there were any),
    `verdict_model` (the model whose reply gave the verdict, else None), `attempts` (how many), `attempt_records`
    (one per attempt, see `_attempt`; the fallback's holds its own `prompt` when its budget is another),
    `prompt_chars`, `prompt` (the budget and what the prompt shows of every part, see `build`), `seconds`, `reply`
    (of the attempt that gave the verdict, else the last reply that was not empty), and `error` (every failure, in
    order) when there is no verdict. With a verdict it also says how much the reviewer saw:
    - `partial_code`: the prompt of the attempt that gave the verdict left out lines of the code; then
      `omitted_code` ([{"path", "lines", "of_lines"}]) and `whole_code` (`_whole_code`: what would show all of it);
    - `not_seen`: the parts the reviewer says it needed and was not shown, when it names any;
    - `partial`: either of the two. A verdict "ok" with `partial` true is not the ok of a full review.
    Replies and exception texts are redacted. Never raises."""
    from cmbagent_lg.self_debug.loop_engineer import redact

    model_name = model_name or getattr(ctx, "review_model", None) or ctx.engineer_model
    rec: dict = {"model": model_name, "verdict": NO_VERDICT, "findings": [], "verdict_model": None, "attempts": 0,
                 "attempt_records": []}
    t0 = time.time()
    timeout_s = _call_timeout(ctx)

    def prompt_for(model):
        size = prompt_budget(ctx, model)
        text, shown = build(bundle, size["chars"], previous=previous)
        return redact(text), {"budget": size["budget"], "context_tokens": size["context_tokens"], **shown}

    try:
        bundle = collect(work_dir, ctx)
        prompt, shown = prompt_for(model_name)
        rec.update(prompt_chars=len(prompt), prompt=shown)
    except Exception as e:  # noqa: BLE001 - a review that cannot be prepared has no verdict; it is never fatal
        rec.update(error=f"{type(e).__name__}: {_redact(e)[:300]}", seconds=round(time.time() - t0, 1))
        return rec

    parsed, text = None, ""

    def attempt(kind, model, text_in, no_thinking=False):
        nonlocal text
        a, got = _attempt(kind, model, text_in, timeout_s, no_thinking=no_thinking)
        text = a.pop("_text", "") or text
        rec["attempt_records"].append(a)
        rec["attempts"] = len(rec["attempt_records"])
        if a.get("failure"):
            print(f"[independent_review] attempt {rec['attempts']} ({kind}, {model}) failed after "
                  f"{a.get('seconds')} s: {a['failure']}" + (f" ({a['detail']})" if a.get("detail") else ""),
                  file=sys.stderr, flush=True)
        return a, got

    first, parsed = attempt("configured", model_name, prompt)
    if parsed is None and _same_model_again(first, model_name):
        why = _WHY[first["failure"]]
        if first["failure"] == "no_findings_block":
            why += f": {first.get('detail') or 'it holds no JSON object with a `findings` list'}."
        note = WORKFLOW_YAML["review_retry"].format(why=why)
        _, parsed = attempt("thinking_off", model_name, prompt + "\n" + note, no_thinking=True)
    fb = fallback_model(ctx, model_name) if parsed is None else None
    if fb:
        fb_prompt, fb_shown = prompt, None
        try:
            if prompt_budget(ctx, fb)["chars"] != shown["budget_chars"]:
                fb_prompt, fb_shown = prompt_for(fb)
        except Exception:  # noqa: BLE001 - the first prompt is still a prompt
            fb_prompt, fb_shown = prompt, None
        a, parsed = attempt("fallback", fb, fb_prompt)
        if fb_shown:
            a.update(prompt_chars=len(fb_prompt), prompt=fb_shown)
    rec.update(reply=text[-20000:], seconds=round(time.time() - t0, 1))
    if parsed is not None:
        rec.update(verdict=parsed["verdict"], findings=parsed["findings"],
                   verdict_model=rec["attempt_records"][-1]["model"])
        if parsed.get("malformed_entries"):
            rec["malformed_entries"] = parsed["malformed_entries"]
        used = rec["attempt_records"][-1].get("prompt") or shown
        rec["partial_code"] = not used["code_whole"]
        if rec["partial_code"]:
            rec.update(omitted_code=used["omitted_code"],
                       whole_code=_whole_code(bundle, ctx, model_name, used, previous))
        if parsed.get("not_seen"):
            rec["not_seen"] = parsed["not_seen"]
        rec["partial"] = rec["partial_code"] or bool(parsed.get("not_seen"))
    else:
        rec["error"] = "; ".join(
            f"{a['kind']} ({a['model']}): {a.get('failure')}" + (f" ({a['detail']})" if a.get("detail") else "")
            for a in rec["attempt_records"])
    return rec


# ── deep_research node ───────────────────────────────────────────────────


def _due(state, ctx) -> Optional[int]:
    """The 1-based index of the step to review now, or None: the step just run was fulfilled, is an engineer step,
    no engineer step follows it, and reviews remain."""
    from cmbagent_lg.workflow import review_on

    if not review_on(ctx) or not state.get("work_dir"):
        return None
    outcomes = state.get("step_outcomes") or []
    if not outcomes or not outcomes[-1].get("fulfilled"):
        return None
    plan = state["plan"]
    n = state.get("step_index", 1) - 1
    if not 1 <= n <= len(plan.sub_tasks) or plan.sub_tasks[n - 1].sub_task_agent != "engineer":
        return None
    if any(s.sub_task_agent == "engineer" for s in plan.sub_tasks[n:]):
        return None
    if rounds_done(state) >= int(getattr(ctx, "review_rounds", 2)):
        return None
    return n


def rounds_done(state) -> int:
    """Reviews done: the state's count, or, after a resume that lost it, the review steps the plan holds."""
    in_plan = sum(1 for s in state["plan"].sub_tasks if getattr(s, "kind", None) == "review")
    return max(int(state.get("review_rounds_done", 0) or 0), in_plan)


_BACKUP_MAX_BYTES = 200 * 1024 * 1024


def _covered_files(wd: Path) -> list:
    """The outputs a review step may change: the top-level files, everything under `data/`, the step scripts."""
    files = [p for p in wd.iterdir() if p.is_file() and not p.is_symlink()] if wd.is_dir() else []
    if (wd / "data").is_dir():
        files += [p for p in (wd / "data").rglob("*") if p.is_file() and not p.is_symlink()]
    if (wd / "codebase").is_dir():
        files += [p for p in (wd / "codebase").glob("step_*.py") if not _SKIP_CODE.search(p.name)]
    return files


def _backup_outputs(work_dir, k: int) -> dict:
    """Copy the outputs a review step may change (`_covered_files`) to `logs/pre_review_K/` with the list of them,
    so the run directory can be made equal to them again if the step fails. {"files": n} or {"skipped": why}
    (more than `_BACKUP_MAX_BYTES`, or a copy that failed): the step is then not inserted."""
    wd = Path(work_dir)
    files = _covered_files(wd)
    total = sum(p.stat().st_size for p in files)
    if total > _BACKUP_MAX_BYTES:
        return {"skipped": f"the outputs hold {total} bytes, more than the {_BACKUP_MAX_BYTES} a backup may take"}
    dest = wd / "logs" / f"pre_review_{k}"
    try:
        for p in files:
            target = dest / "files" / p.relative_to(wd)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
        (dest / "list.json").write_text(json.dumps(sorted(str(p.relative_to(wd)) for p in files)))
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)
        return {"skipped": f"the backup failed: {e}"}
    return {"files": len(files)}


def _restore_outputs(work_dir, k: int) -> dict:
    """Make the outputs equal to the backup taken before review step K: put back every backed-up file and remove
    every covered file that was not there then. {"restored": n, "removed": [paths]}, or {"error": why}."""
    wd = Path(work_dir)
    src = wd / "logs" / f"pre_review_{k}"
    try:
        listed = set(json.loads((src / "list.json").read_text()))
    except (OSError, ValueError) as e:
        return {"error": f"no usable backup ({e})"}
    removed = []
    for p in _covered_files(wd):
        rel = str(p.relative_to(wd))
        if rel not in listed:
            p.unlink(missing_ok=True)
            removed.append(rel)
    n = 0
    for rel in sorted(listed):
        b = src / "files" / rel
        if b.is_file():
            target = wd / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(b, target)
            n += 1
    return {"restored": n, "removed": removed}


def _note_round(logs: Path, k: int, extra: dict) -> None:
    try:
        p = logs / f"review_round_{k}.json"
        rec = json.loads(p.read_text())
        rec.update(extra)
        p.write_text(json.dumps(rec, indent=1, default=str))
    except (OSError, ValueError):
        pass


def _after_failed_review_step(state, ctx):
    """The step that checked a review's findings failed: make the outputs equal to the backup from before it, empty
    its manifest and replace its summary (so nothing of the failed attempt is harvested or read as a result), record
    the failure on its outcome, count it as done (the run's own plan had completed), and stop reviewing. A step whose
    outputs could not be restored keeps its failed outcome."""
    from cmbagent_lg.deep_research.nodes import _checkpoint

    k = rounds_done(state)
    n = state.get("step_index", 1) - 1
    wd = Path(state["work_dir"])
    res = _restore_outputs(wd, k)
    outcomes = list(state.get("step_outcomes") or [])
    last = dict(outcomes[-1])
    rounds = int(getattr(ctx, "review_rounds", 2))
    if "error" in res:
        last.update(review_step_failed=True, review_restore_error=res["error"])
        outcomes[-1] = last
        print(f"[independent_review] the review step failed and its outputs could not be restored ({res['error']});"
              " the step stays failed", file=sys.stderr, flush=True)
        return {"step_outcomes": outcomes, "review_rounds_done": rounds}
    note = (f"the check of review {k}'s findings failed ({last.get('reason')}); the outputs were made equal to those "
            f"from before it ({res['restored']} file(s) put back, {len(res['removed'])} created by it removed)")
    last.update(fulfilled=True, review_step_failed=True, review_reason=last.get("reason"), reason=note,
                review_restore=res)
    outcomes[-1] = last
    manifest = wd / "logs" / f"step_{n}_data_manifest.json"
    try:
        rec = json.loads(manifest.read_text()) if manifest.is_file() else {}
        rec.update(files=[], review_step_failed=True, note=note)
        manifest.write_text(json.dumps(rec, indent=2))
    except (OSError, ValueError):
        pass
    summaries = list(state.get("step_summaries") or [])
    if summaries:
        summaries[-1] = f"### Step {n} (engineer): review check\n\n({note}; nothing of it is a result)"
    print(f"[independent_review] {note}; the run continues", file=sys.stderr, flush=True)
    try:
        _checkpoint(state.get("work_dir"), state["plan"], outcomes, summaries)
    except Exception:  # noqa: BLE001
        pass
    return {"step_outcomes": outcomes, "step_summaries": summaries, "review_rounds_done": rounds}


def independent_review(state, runtime):
    """Review the work after the last engineer step; with findings, insert the step that checks them. After that
    step fails, restore the outputs from before it and let the run go on (`_after_failed_review_step`). Never
    raises. A pass that did something is timed in `logs/timing.json` (`run_timing.review_done`)."""
    t0 = time.perf_counter()
    out = _independent_review(state, runtime)
    try:
        from cmbagent_lg.workflow import run_timing

        run_timing.review_done(runtime.context, state.get("work_dir"), time.perf_counter() - t0, out)
    except Exception:  # noqa: BLE001 - timing is a record, never a cause of failure
        pass
    return out


def _independent_review(state, runtime):
    ctx = runtime.context
    plan = state.get("plan")
    outcomes = state.get("step_outcomes") or []
    n_last = state.get("step_index", 1) - 1
    if (plan is not None and outcomes and not outcomes[-1].get("fulfilled") and state.get("work_dir")
            and 1 <= n_last <= len(plan.sub_tasks) and getattr(plan.sub_tasks[n_last - 1], "kind", None) == "review"):
        return _after_failed_review_step(state, ctx)
    try:
        return _review_round(state, ctx)
    except Exception as e:  # noqa: BLE001 - a review that fails has no verdict; the run's own outcome stands
        from cmbagent_lg.workflow import review_on

        why = f"the review raised {type(e).__name__}: {_redact(e)[:300]}"
        rounds = int(getattr(ctx, "review_rounds", 2))
        try:
            if not review_on(ctx):     # no review was asked for: nothing is missing
                print(f"[independent_review] skipped after an error: {why}", file=sys.stderr, flush=True)
                return {"review_rounds_done": rounds}
            return _unavailable(state, ctx, why)
        except Exception:  # noqa: BLE001 - the flag is a record, never a cause of failure
            return {"review_rounds_done": rounds, "review_unavailable": True}


def _unavailable(state, ctx, why: str) -> dict:
    """No review of this round gave a verdict: the work goes on unreviewed, and says so. The outcome of the step
    that was to be reviewed gets `review_unavailable` and the reason (and so does the run record, which holds the
    outcomes), the state carries `review_unavailable`, and no further review is made: the same attempts would be
    made again."""
    from cmbagent_lg.deep_research.nodes import _checkpoint

    why = _redact(why)
    out: dict = {"review_rounds_done": int(getattr(ctx, "review_rounds", 2)), "review_unavailable": True}
    print(f"[independent_review] NO VERDICT: {why}; the work is not reviewed and the run continues",
          file=sys.stderr, flush=True)
    outcomes = [dict(o) if isinstance(o, dict) else o for o in (state.get("step_outcomes") or [])]
    if outcomes and isinstance(outcomes[-1], dict):
        outcomes[-1].update(review_unavailable=True, review_unavailable_reason=why)
        out["step_outcomes"] = outcomes
        try:
            _checkpoint(state.get("work_dir"), state["plan"], outcomes, list(state.get("step_summaries") or []))
        except Exception:  # noqa: BLE001
            pass
    return out


def _clear_unavailable(state) -> tuple:
    """(state update, what was cleared) after a review that gave a verdict. An earlier review of this run may have
    ended without one and flagged a step's outcome (`_unavailable`); a resume that lost the round counter makes the
    review due again, and once it has answered the work is reviewed: the flag and its reason are taken off every
    outcome and off the state, and the run and status records are written again. ({}, []) when nothing was flagged."""
    from cmbagent_lg.deep_research.nodes import _checkpoint

    outcomes = list(state.get("step_outcomes") or [])
    cleared = []
    for i, o in enumerate(outcomes):
        if isinstance(o, dict) and o.get("review_unavailable"):
            cleared.append({"step_number": o.get("step_number"), "reason": o.get("review_unavailable_reason")})
            outcomes[i] = {key: v for key, v in o.items()
                           if key not in ("review_unavailable", "review_unavailable_reason")}
    if not cleared:
        return ({"review_unavailable": False} if state.get("review_unavailable") else {}), []
    try:
        _checkpoint(state.get("work_dir"), state["plan"], outcomes, list(state.get("step_summaries") or []))
    except Exception:  # noqa: BLE001
        pass
    return {"step_outcomes": outcomes, "review_unavailable": False}, cleared


_PARTIAL_KEYS = ("review_partial", "review_partial_code", "review_omitted_code", "review_not_seen",
                 "review_partial_note")


def _partial(answered: list) -> dict:
    """How much the reviews that answered saw, for the round's record: `review_partial` (none of them was a full
    review: each had lines of the code left out of its prompt, or named parts it was not shown), `partial_code`
    (none of them was shown all of the code), `omitted_code` and `whole_code` (of the first, when `partial_code`),
    `not_seen` (what any of them named) and `review_partial_note` (the reason in words, "" for a full review)."""
    partial = bool(answered) and all(r.get("partial_code") or r.get("not_seen") for r in answered)
    partial_code = bool(answered) and all(r.get("partial_code") for r in answered)
    not_seen: list = []
    for r in answered:
        not_seen += [x for x in r.get("not_seen") or [] if x not in not_seen]
    out = {"review_partial": partial, "partial_code": partial_code,
           "omitted_code": (answered[0].get("omitted_code") or []) if partial_code else [], "not_seen": not_seen}
    why = []
    if partial_code:
        lines = "; ".join(f"{o.get('path')} lines " + ", ".join(f"{a}-{z}" for a, z in o.get("lines") or [])
                          for o in out["omitted_code"])
        why.append(f"lines of the code were not shown to the reviewer ({lines})")
        if isinstance(answered[0].get("whole_code"), dict):
            out["whole_code"] = answered[0]["whole_code"]
            why.append(str(out["whole_code"].get("note") or ""))
    if partial and not_seen:
        why.append(f"the reviewer named {len(not_seen)} part(s) it needed and was not shown")
    out["review_partial_note"] = _redact("; ".join(x for x in why if x)) if partial else ""
    return out


def _record_partial(state, cleared: dict, partial: dict) -> dict:
    """The state update after a verdict "ok", for how much the review saw. After a partial review the outcome of
    the reviewed step gets `review_partial`, `review_partial_code`, `review_omitted_code`, `review_not_seen` and
    `review_partial_note`, the state carries `review_partial`, and the run and status records are written again
    (`logs/analysis_status.json` then lists the step under `review_partial_steps`). After a full review these keys
    are taken off every outcome that had them (a review made again after a resume). {} when there is nothing to
    set and nothing to take off, so a full review leaves the outcomes as they were."""
    from cmbagent_lg.deep_research.nodes import _checkpoint

    base = cleared.get("step_outcomes") or state.get("step_outcomes") or []
    flagged = any(isinstance(o, dict) and o.get("review_partial") for o in base)
    if not partial.get("review_partial") and not flagged:
        return {"review_partial": False} if state.get("review_partial") else {}
    outcomes = [{key: v for key, v in o.items() if key not in _PARTIAL_KEYS} if isinstance(o, dict) else o
                for o in base]
    if partial.get("review_partial") and outcomes and isinstance(outcomes[-1], dict):
        outcomes[-1].update(review_partial=True, review_partial_code=partial["partial_code"],
                            review_omitted_code=partial["omitted_code"], review_not_seen=partial["not_seen"],
                            review_partial_note=partial["review_partial_note"])
    try:
        _checkpoint(state.get("work_dir"), state["plan"], outcomes, list(state.get("step_summaries") or []))
    except Exception:  # noqa: BLE001
        pass
    return {"step_outcomes": outcomes, "review_partial": bool(partial.get("review_partial"))}


def _review_round(state, ctx):
    from cmbagent_lg.planning.schemas import Step

    n = _due(state, ctx)
    if n is None:
        return {}
    k = rounds_done(state) + 1
    samples = max(1, int(getattr(ctx, "review_samples", 1)))
    logs = Path(state["work_dir"]) / "logs"
    previous = None
    if k > 1:
        # The round after a fix sees what the last round found and the delivered files from before the fix.
        try:
            last = json.loads((logs / f"review_round_{k - 1}.json").read_text())
            previous = {"findings": last.get("findings_sent") or [], "delivered": last.get("delivered") or {}}
        except (OSError, ValueError):
            previous = None
    delivered = split_delivered(state["work_dir"], ctx)["delivered"]
    records = [review_once(state["work_dir"], ctx, previous=previous) for _ in range(samples)]
    findings, titles = [], set()
    for r in records:
        for f in r.get("findings") or []:
            t = str(f.get("title", "")).strip().lower()
            if t not in titles:
                titles.add(t)
                findings.append(f)
    findings = findings[:MAX_FINDINGS * samples]
    # A review answered when it gave a verdict or findings; the round has a verdict when one review answered.
    answered = [r for r in records if r.get("verdict") in ("ok", "findings") or r.get("findings")]
    verdict = "findings" if findings else ("ok" if answered else NO_VERDICT)
    models = []
    for r in answered:
        m = r.get("verdict_model") or r.get("model")
        if m and m not in models:
            models.append(m)
    # A verdict where an earlier review of this run had none: the stale flag goes, the round's record keeps why.
    cleared, earlier = _clear_unavailable(state) if verdict != NO_VERDICT else ({}, [])
    partial = _partial(answered)
    try:
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"review_round_{k}.json").write_text(json.dumps(
            {"round": k, "after_step": n, "verdict": verdict, "verdict_models": models,
             "reviews_failed": len(records) - len(answered), "review_unavailable": verdict == NO_VERDICT,
             **partial,
             "reviews": records, "findings_sent": findings, "delivered": delivered,
             "follows_fix": previous is not None, **({"earlier_no_verdict": earlier} if earlier else {})},
            indent=1, default=str))
    except OSError:
        pass
    print(f"[independent_review] round {k} after step {n}: {verdict}, {len(findings)} finding(s) from "
          f"{len(answered)} of {samples} review(s)"
          + (f"; PARTIAL REVIEW: {partial['review_partial_note']}" if partial["review_partial"] else "")
          + "".join(f"\n  - {f.get('title')}" for f in findings), file=sys.stderr, flush=True)
    if verdict == NO_VERDICT:
        errors = "; ".join(str(r.get("error")) for r in records if r.get("error"))
        return _unavailable(state, ctx, f"no review of round {k} gave a verdict" + (f" ({errors})" if errors else ""))
    if not findings:
        # Nothing to check: no further review either (the work has not changed since). An ok of a review that did
        # not see everything is recorded as that.
        return {**cleared, "review_rounds_done": int(getattr(ctx, "review_rounds", 2)),
                **_record_partial(state, cleared, partial)}
    backup = _backup_outputs(state["work_dir"], k)
    if "skipped" in backup:
        # Without a backup a failed fix could not be undone: the findings are recorded, not applied.
        print(f"[independent_review] findings recorded but not applied: {backup['skipped']}", file=sys.stderr,
              flush=True)
        _note_round(logs, k, {"not_applied": backup["skipped"]})
        return {**cleared, "review_rounds_done": int(getattr(ctx, "review_rounds", 2))}
    plan = state["plan"]
    step = Step(sub_task=WORKFLOW_YAML["review_step"].strip(), sub_task_agent="engineer", kind="review",
                bullet_points=list(WORKFLOW_YAML["review_bullets"]) + format_findings(findings))
    tasks = list(plan.sub_tasks)
    tasks.insert(n, step)
    return {**cleared, "plan": plan.model_copy(update={"sub_tasks": tasks}), "review_rounds_done": k,
            "review_inserted": True}
