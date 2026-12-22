"""The independent review at the end of every workflow (`deep_research` node `independent_review`).

After the last engineer step of the plan has been fulfilled, a reviewer that did none of the work reads what the
engineers were given and what they left behind: the task (with the caller's instructions), the scripts with line
numbers, what was run and printed (the loop transcripts, or the step logs of the one-shot engineer), the small output
files, the delivered files and the engineers' accounts. It returns at most `MAX_FINDINGS` findings, each with its
evidence and the fix or check it asks for. With findings, one engineer step is inserted after the reviewed one, told
to check each finding, fix what it confirms and refute the rest; the step after it (a final report, say) runs as
planned. At most `PlanContext.review_rounds` reviews, each of `review_samples` independent calls whose findings are
sent together. The inserted steps are bounded by `review_rounds`, one per round at most, and take no slot of the
plan's step cap (`deep_research.nodes.merge_plan`), so the plan's own remaining steps always run after them.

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
a model with a large context window), and the reviewer must see the code it reviews. The code is every Python and
shell source file of the run directory (`collect`): the newest script of every step first, then the files those
import or name, then every other one. Reading imports finds some of the files a step uses and not all (a package,
a name built at run time, a shell file), so it only moves a file forward. The other parts give up space before a
line of that code does (`build` has the order): the files the caller put in the run directory, the transcripts and
logs, the earlier versions of steps' scripts (history, shown as diffs against the scripts that replaced them), then
the long passages of the task. Code is cut only when it alone does not fit, where a function or a block begins, and
the prompt lists the line ranges that are missing. A file at the top of the run directory is not read as delivered
when the caller names it (`review_exclude_files`) or when it was there before the first step ran and has not
changed since; a file that adds nothing to the task text is listed with a note, and one that repeats the task and
adds to it is shown as what it adds (`split_delivered`). The prompt tells the reviewer which parts are whole and
which are cut or absent, and the findings block has a `not_seen` list for what it needed and was not shown.

A review is a full one only when its prompt held every line of every source file and all of the task text, and the
reviewer named nothing under `not_seen`. Anything less is a partial review, and an "ok" from it is recorded as
that: the round's record, the reviewed step's outcome, the status record and the graph state say so
(`review_partial`), with the lines, the files and the characters that were not shown.

Ported from the benchmark's opencode+review harness (its review_phase.py), where a reviewer
of the agent's own model found the dominant cause in 4 of 6 wrong answers and raised no finding on 14 correct ones.
Every review is written to `logs/review_round_K.json`, with each of its attempts and with what its prompt showed of
every part.
"""

from __future__ import annotations

import bisect
import contextvars
import difflib
import filecmp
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
# The smallest budget a context may set. The parts whose size does not follow the budget are bounded (the
# instructions, the list of the parts, the names of the files that are not shown, the text of the section of a
# previous round), so a prompt of this size holds them, the floors of the other parts and the opening of the code
# section (`build`).
MIN_PROMPT_CHARS = 20_000
# Kept free in every prompt for the note the second attempt of the same model is sent with it (`review_retry`).
RETRY_ROOM = 1000
_ENGINE_DIRS = {"codebase", "logs", "planning", "chats", "__pycache__", ".git"}
_TEXT_OUT = (".log", ".txt", ".out", ".csv", ".md", ".json")
# Source files: every one of them in the run directory is code of the review (`collect`).
_CODE_EXT = (".py", ".sh", ".bash")
# The copy the executor keeps of a script that failed or was sent back: superseded, never code of the review.
_SKIP_CODE = re.compile(r"_(failure|bounced)_\d+\.py$")
_STEP_SCRIPT = re.compile(r"codebase/step_(\d+)\.py")
# The directories the loop engineer keeps its probes and its tool outputs in: never code of the review.
_LOOP_DIR = re.compile(r"step_\d+_(scratch|loop_outputs)")
# Directories of installed packages (and any directory that holds `pyvenv.cfg`): libraries, not code of the run.
_INSTALLED_DIRS = {"site-packages", "dist-packages", "node_modules"}
# At most this many source files are read, each up to `_CODE_READ_BYTES` and all of them up to `_CODE_READ_TOTAL`;
# the walk of the run directory looks at no more than `_WALK_MAX` files. A review that met one of these bounds has
# not been shown all of the code, and says so.
_CODE_MAX_FILES = 300
_CODE_READ_BYTES = 400_000
_CODE_READ_TOTAL = 20_000_000
_WALK_MAX = 50_000
# An earlier step's script is an earlier version of a later step's when their unified diff takes at most this share
# of the characters of the earlier script; scripts longer than `_DIFF_MAX_LINES` are not compared.
_EARLIER_SHARE = 0.5
_DIFF_MAX_LINES = 5000
_IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import[ \t]+([^\n#]+)|import[ \t]+([^\n#]+))", re.M)
_DEFINITION = re.compile(r"(?:async[ \t]+def|def|class)[ \t]+(\w+)")
# A line of the outermost level that continues the statement before it.
_CONTINUES = re.compile(r"(else|elif|except|finally)\b")
# The loop transcript is shown with long commands and long outputs clipped to these sizes (ran, printed), the first
# pair that fits.
_LEVELS = ((1500, 3000), (1000, 2000), (600, 1200), (300, 600))
# What the list of the parts (`_notice`), the section titles and the names of the files that are not shown may take
# of a prompt.
_NOTICE_MAX = 3000
_FRAME = 700
_OTHER_MAX = 1500
# A file is shown with at least this many characters, or not at all.
_FILE_MIN = 300
# The files whose omitted lines the opening of the code section lists one by one; the others are counted and named.
_CUT_LISTED = 12
_TASK_EXTRA = "\n\n----- INSTRUCTIONS GIVEN WITH THE TASK -----\n"
# A passage of the task (the text between two blank lines) longer than this is a long one: when the task has to give
# up space, the long passages are shortened to their beginning before any passage is left out.
_PASSAGE_MIN = 1200
# The record of what was in the run directory before the first step ran (`record_files_before`).
FILES_BEFORE = "files_before_first_step.json"
_FILES_BEFORE_MAX = 2000
# A file adds nothing to the task text when it holds at least this many characters besides whitespace and all of them
# stand in the task text; such a file is shown with its content when that is at most `_COPY_SHOW_MAX` characters.
_COPY_MIN_CHARS = 200
_COPY_SHOW_MAX = 2000
# A finding of the previous round is shown in at most this many characters.
_FINDING_MAX = 3000
_BIG = 10 ** 9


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


def _cut_counted(s: str, n: int, head: float = 2 / 3) -> tuple:
    """(text, omitted): `s` in at most `n` characters, and how many of its characters are not shown. Whole, or its
    beginning and its end around a line that counts what is left out (`head`: the share of the beginning). ""
    when `n` has no room for that line and some text."""
    if len(s) <= n:
        return s, 0
    keep = n - 40
    if keep < 40:
        return "", len(s)
    h = int(keep * head)
    return s[:h] + f"\n...[{len(s) - keep} characters omitted]...\n" + s[len(s) - (keep - h):], len(s) - keep


def _cut(s: str, n: int, head: float = 2 / 3) -> str:
    """`s` in at most `n` characters (`_cut_counted`)."""
    return _cut_counted(s, n, head)[0]


def _some(names: list, most: int, chars: int) -> str:
    """The first of `names`, at most `most` and within `chars` characters, then how many more there are."""
    out, used = [], 0
    for x in names[:most]:
        if used + len(x) + 2 > chars - 30:
            break
        out.append(x)
        used += len(x) + 2
    more = len(names) - len(out)
    return "; ".join(out) + ((f"; and {more} more" if out else f"{more} (their names take too much room)")
                             if more else "")


def number_lines(text: str, width: Optional[int] = None) -> str:
    lines = text.splitlines()
    w = width or len(str(len(lines)))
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
    was run, what was printed). A row whose arguments are not an object (a text, a list) is shown with them as they
    are: what a transcript holds never makes a review impossible."""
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
            if r.get("kind") == "model" and str(r.get("text") or "").strip():
                rows.append(("model", str(r["text"]).strip()))
            elif r.get("kind") == "tool":
                a = r.get("args") or {}
                if isinstance(a, dict):
                    ran, path = a.get("command") or a.get("content") or json.dumps(a, default=str), a.get("path", "")
                else:
                    ran, path = (a if isinstance(a, str) else json.dumps(a, default=str)), ""
                rows.append(("tool", r.get("tool"), path, str(ran), str(r.get("output", ""))))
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
    of them a review counts as delivered, and how it shows them, is `split_delivered`'s to say."""
    return {rel: _read(p, limit) for rel, p, limit in _top_files(work_dir)[:_DELIVERED_MAX_FILES]}


def _norm(text: str) -> str:
    """A text as it is compared with another: without its whitespace."""
    return "".join(re.findall(r"\S+", str(text)))


def task_text(ctx) -> str:
    """The task as a review shows it: the task, then the instructions the caller gave with it."""
    extra = (getattr(ctx, "planner_append_instructions", "") or "").strip()
    return ctx.main_task + (_TASK_EXTRA + extra if extra else "")


def in_task_text(text: str, task_norm: str) -> bool:
    """Whether a file adds nothing to the task text, which the prompt shows already: whitespace apart, all of its
    content stands in the task text (`task_norm`: the task as shown, `_norm`) in one piece, and it is not a few
    words (`_COPY_MIN_CHARS`). The task itself, a form or a list of instructions the task quotes. A file that holds
    anything else, a title, a value or a line, is not one, however much of the task it repeats."""
    n = _norm(text)
    return len(n) >= _COPY_MIN_CHARS and n in task_norm


def _locate(text: str, needle_norm: str) -> Optional[tuple]:
    """(start, end) of the first place in `text` where `needle_norm` (a text without whitespace) stands, whitespace
    apart; None when it does not."""
    starts, offsets, pieces, n = [], [], [], 0
    for m in re.finditer(r"\S+", text):
        starts.append(m.start())
        offsets.append(n)
        pieces.append(m.group())
        n += len(m.group())
    k = "".join(pieces).find(needle_norm) if needle_norm else -1
    if k < 0:
        return None

    def at(pos):                        # the place in `text` of character `pos` of the text without whitespace
        i = bisect.bisect_right(offsets, pos) - 1
        return starts[i] + pos - offsets[i]

    return at(k), at(k + len(needle_norm) - 1) + 1


def as_shown(text: str, task_norm: str, main_norm: str = "") -> tuple:
    """(kind, text): how a prompt shows a file of the run directory, by how its content stands to the task text
    (`task_norm`: the task as shown, `main_norm`: the task alone; whitespace is ignored in every comparison).
    - "copy": the file adds nothing to the task text (`in_task_text`). Shown as a note that says so, with the
      content when it is short (`_COPY_SHOW_MAX`) and else with its first and last words. The file stays listed
      with the others: a deliverable left exactly as the form the task quotes is then seen to be that.
    - "adds": the whole task stands in the file beside something else (a title, an answer under the repeated
      task). Shown as that something else, with one line in the place of the task text.
    - "": any other file, shown as it is."""
    n = _norm(text)
    if in_task_text(text, task_norm):
        if n in (task_norm, main_norm):
            return "copy", (f"[This file is the task text shown under TASK ({len(text)} characters, whitespace apart): "
                            "it adds nothing to it and is not shown a second time.]")
        note = (f"[All of this file ({len(text)} characters) stands word for word in the task text shown under TASK, "
                "whitespace apart: it is identical to a passage of the task and adds nothing to it.")
        if len(text) <= _COPY_SHOW_MAX:
            return "copy", note + " Its content:]\n" + text
        flat = " ".join(text.split())
        return "copy", note + f' It is not shown a second time. It begins "{flat[:120]}" and ends "{flat[-80:]}".]'
    for needle in (task_norm, main_norm):
        if _COPY_MIN_CHARS <= len(needle) < len(n):
            at = _locate(text, needle)
            if at:
                mark = (f"[... here the file repeats the task text shown under TASK ({at[1] - at[0]} characters), "
                        "which is not shown a second time; the rest of the file is shown ...]")
                return "adds", "\n".join(x for x in (text[:at[0]].rstrip(), mark, text[at[1]:].lstrip()) if x)
    return "", text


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
    is reviewed was put there by the caller: an input, not a deliverable. A file that cannot be read is recorded
    without a digest (it is then never an input) and the others keep their record. Written once and never
    overwritten: a run started again in the same directory finds the files of the first one there, and those are
    not inputs. Never raises."""
    try:
        wd = Path(work_dir)
        dest = wd / "logs" / FILES_BEFORE
        if dest.exists():
            return
        files: dict = {}
        for base in (wd, wd / "data"):
            for p in sorted(base.iterdir()) if base.is_dir() else []:
                try:
                    if p.is_file() and not p.is_symlink() and len(files) < _FILES_BEFORE_MAX:
                        files[str(p.relative_to(wd))] = _signature(p)
                except OSError as e:
                    files[str(p.relative_to(wd))] = {"unreadable": type(e).__name__}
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
    - "inputs": {path: text} that were in the run directory before the first step ran and have not changed since
      (`record_files_before`; none without that record); shown last, when there is room;
    - "delivered": {path: text}, the rest, at most `_DELIVERED_MAX_FILES`: what the work delivered.
    The text of a file is its content as a prompt shows it (`as_shown`): a file that adds nothing to the task text
    is a note, and a file that repeats the task and adds to it is what it adds. These are named in "task_copies"
    and "repeats_task" ([paths]); among the delivered files the task copies come last. A file that cannot be read
    is shown as a line that says so."""
    wd = Path(work_dir)
    patterns = _exclude_patterns(ctx)
    task_norm, main_norm = _norm(task_text(ctx)), _norm(ctx.main_task)
    before = _files_before(wd)
    out: dict = {"excluded": [], "task_copies": [], "repeats_task": [], "inputs": {}, "delivered": {}}
    copies: dict = {}
    for rel, p, limit in _top_files(wd):
        if _excluded(rel, patterns):
            out["excluded"].append(rel)
            continue
        try:
            with open(p, "rb") as fh:
                kind, text = as_shown(fh.read(limit).decode("utf-8", "replace"), task_norm, main_norm)
        except OSError as e:
            kind, text = "", f"[this file could not be read: {type(e).__name__}]"
        was = before.get(rel)
        try:
            unchanged = isinstance(was, dict) and bool(was.get("sha256")) and _signature(p) == was
        except OSError:
            unchanged = False
        if not unchanged and len(out["delivered"]) + len(copies) >= _DELIVERED_MAX_FILES:
            continue
        if kind:
            out["task_copies" if kind == "copy" else "repeats_task"].append(rel)
        if unchanged:
            out["inputs"][rel] = text
        elif kind == "copy":
            copies[rel] = text
        else:
            out["delivered"][rel] = text
    out["delivered"].update(copies)
    return out


def _once(files: dict) -> list:
    """[{"path", "text", "label"?, "also"?}] of {path: text}: files with the same text are shown once, under the
    first path, with a title that names the others (`also`)."""
    out, first = [], {}
    for path, text in files.items():
        text = str(text)
        if text in first and text.strip():
            first[text].setdefault("also", []).append(path)
        else:
            first[text] = {"path": path, "text": text}
            out.append(first[text])
    for f in out:
        if f.get("also"):
            f["label"] = f"{f['path']} (the same content: {_some(f['also'], 6, 300)})"
    return out


# ── what a review reads ──────────────────────────────────────────────────


def _read_code(p: Path, limit: int = _CODE_READ_BYTES) -> dict:
    """What a review reads of a source file: {"text", "lines", "bytes", "read_bytes", "unread"}. A file of at most
    `limit` bytes is read whole. Of a longer one the lines that end within `limit` are read (when its first line
    is longer than that, the beginning of that line), and the rest is counted: `lines` is the number of lines of
    the whole file and `unread` is [first, last] of the lines that were not read, None for a file read whole."""
    size = p.stat().st_size
    with open(p, "rb") as fh:
        data = fh.read(limit + 1)
        if len(data) <= limit:
            text = data.decode("utf-8", "replace")
            return {"text": text, "lines": len(text.splitlines()), "bytes": len(data), "read_bytes": len(data),
                    "unread": None}
        end = data.rfind(b"\n", 0, limit)
        kept = data[:end + 1] if end >= 0 else data[:limit]
        text = kept.decode("utf-8", "replace")
        read_lines = len(text.splitlines())
        # The lines of the rest, counted without holding it: its line ends, and one more for a last line without one.
        fh.seek(len(kept))
        rest, last = 0, b"\n"
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            rest += chunk.count(b"\n")
            last = chunk[-1:]
        rest += 0 if last == b"\n" else 1
        # A first line cut inside it is shown in part and counted as not read.
        first = read_lines + 1 if end >= 0 else max(read_lines, 1)
        lines = read_lines + rest if end >= 0 else max(read_lines, 1) - 1 + rest
        return {"text": text, "lines": lines, "bytes": max(size, len(kept)), "read_bytes": len(kept),
                "unread": [first, max(lines, first)]}


def _diff_against(old: dict, new: dict) -> Optional[str]:
    """The unified diff that turns the script `old` into `new` when it is short enough for `old` to count as an
    earlier version of `new` (`_EARLIER_SHARE`); None otherwise, and for scripts that were read in part or are too
    long to compare."""
    a, b = old["text"].splitlines(), new["text"].splitlines()
    if old.get("unread") or new.get("unread") or not a or max(len(a), len(b)) > _DIFF_MAX_LINES:
        return None
    if difflib.SequenceMatcher(None, a, b, autojunk=False).quick_ratio() < 0.5:
        return None
    text = "\n".join(difflib.unified_diff(a, b, fromfile=old["path"], tofile=new["path"], lineterm="", n=3))
    return text if text and len(text) <= _EARLIER_SHARE * len(number_lines(old["text"])) else None


def _order_code(code: list) -> list:
    """The source files of a run directory in the order a review places them, each with its `role`:
    - "step": `codebase/step_N.py`, the script of step N as the executor ran it or took it over, in step order;
    - "used": a file that a step's script, or one it uses, imports or names (a module, a package directory, a
      file name in a command);
    - "code": every other source file, newest first. It is code of the review like the others: what a step runs
      through a package, a name it builds or a shell file is not found by reading imports, so finding a use only
      moves a file forward and never takes one out;
    - "earlier": the script of a step that a later step's script replaced (`_diff_against`), with `replaced_by`
      and `diff`. It is history, shown as that diff, after the others.
    Without any step script every file is a "script", newest first. Of two files with the same content the first
    in this order is kept and names the other (`also`)."""
    for c in code:
        m = _STEP_SCRIPT.fullmatch(Path(c["path"]).as_posix())
        c["role"], c["step"] = ("step", int(m.group(1))) if m else ("code", None)
    ordered = sorted((c for c in code if c["role"] == "step"), key=lambda c: c["step"])
    ordered += sorted((c for c in code if c["role"] != "step"), key=lambda c: -c["mtime"])
    seen, kept = {}, []
    for c in ordered:
        h = c["path"] if c.get("unread") else hashlib.sha256(c["text"].encode()).hexdigest()
        if h in seen:
            seen[h].setdefault("also", []).append(c["path"])
        else:
            seen[h] = c
            kept.append(c)
    steps = [c for c in kept if c["role"] == "step"]
    if not steps:
        for c in kept:
            c["role"] = "script"
        return kept
    for i, c in enumerate(steps[:-1]):
        best = None
        for later in {id(x): x for x in (steps[i + 1], steps[-1])}.values():
            diff = _diff_against(c, later)
            if diff is not None and (best is None or len(diff) < len(best[0])):
                best = (diff, later["path"])
        if best:
            c["role"], c["diff"], c["replaced_by"] = "earlier", best[0], best[1]
    current = [c for c in steps if c["role"] == "step"]
    queue = list(current)
    while queue:
        text = queue.pop()["text"]
        words = set(re.findall(r"[A-Za-z_]\w*", " ".join(" ".join(g for g in m.groups() if g)
                                                         for m in _IMPORT.finditer(text))))
        for c in kept:
            p = Path(c["path"])
            if c["role"] == "code" and (p.stem in words or p.name in text
                                        or any(part in words for part in p.parts[:-1] if part != "codebase")):
                c["role"] = "used"
                queue.append(c)
    return (current + [c for c in kept if c["role"] == "used"] + [c for c in kept if c["role"] == "code"]
            + [c for c in steps if c["role"] == "earlier"])


def collect(work_dir, ctx) -> dict:
    """Everything the reviewer may read, from the run directory and the run context.

    The code is every Python and shell source file of the run directory (`_CODE_EXT`), at any depth, except the
    engine's records (`logs/`, `planning/`), the scratch directories of the loop (`_LOOP_DIR`),
    the copies of scripts that failed or were sent back (`_SKIP_CODE`), hidden directories and installed packages
    (`_INSTALLED_DIRS`, a directory with `pyvenv.cfg`). When there are more than `_CODE_MAX_FILES` of them, more
    than `_CODE_READ_TOTAL` bytes, or more than `_WALK_MAX` files in the directory, the steps' scripts and the
    files of `codebase/` are read first and `code_not_read` ({"files", "paths", "why"}) names the others. It
    names too a source file that is a symbolic link or cannot be opened, and a linked directory under `codebase/`:
    links are not followed. A review with `code_not_read` has not been shown all of the code. The other files
    are taken from at most three directories down."""
    wd = Path(work_dir)
    extra = (getattr(ctx, "planner_append_instructions", "") or "").strip()
    top = split_delivered(wd, ctx)
    at_top = set(top["delivered"]) | set(top["inputs"]) | set(top["excluded"])
    patterns = _exclude_patterns(ctx)
    b = {"task": task_text(ctx), "task_main": ctx.main_task, "task_extra": extra, "code": [], "outputs": [],
         "reports": [], "other": [], "work_dir": wd,
         "delivered": _once(top["delivered"]), "inputs": _once(top["inputs"]),
         "task_copies": list(top["task_copies"]), "repeats_task": list(top["repeats_task"]),
         "excluded": list(top["excluded"])}
    found, left, reasons, looked = [], [], [], 0
    for root, dirs, files in os.walk(wd):
        rel_root = Path(root).relative_to(wd)
        top_dir = rel_root.parts[0] if rel_root.parts else ""
        records = top_dir in ("logs", "planning")
        keep = []
        for d in sorted(dirs):
            if d.startswith(".") or d == "__pycache__" or _LOOP_DIR.fullmatch(d):
                continue
            if (Path(root) / d).is_symlink():
                # A linked directory is not followed. Under `codebase/` it may hold code a step uses.
                if (top_dir or d) == "codebase":
                    left.append(f"{rel_root / d}/")
                else:
                    b["other"].append(f"{rel_root / d}/ (a link to a directory, not read)")
                continue
            if d in _INSTALLED_DIRS or (Path(root) / d / "pyvenv.cfg").is_file():
                b["other"].append(f"{rel_root / d}/ (installed packages, not read)")
                continue
            keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            p = Path(root) / f
            rel = str(p.relative_to(wd))
            if p.is_symlink():
                if f.endswith(_CODE_EXT) and not records:
                    left.append(rel)                    # a linked source file: code, and not read
                continue
            if not p.is_file():
                continue
            looked += 1
            if looked > _WALK_MAX:
                reasons.append(f"the run directory holds more than {_WALK_MAX} files and was not read to its end")
                break
            st = p.stat()
            if f.endswith(_CODE_EXT):
                if not records and not _SKIP_CODE.search(f):
                    found.append((rel, p, st.st_mtime))
            elif len(rel_root.parts) > 3:
                continue
            elif top_dir == "reports" or (top_dir == "logs" and f.endswith("_report.md")):
                b["reports"].append({"path": rel, "text": _read(p, 60_000), "mtime": st.st_mtime})
            elif top_dir in _ENGINE_DIRS or rel in at_top:
                continue
            elif _excluded(rel, patterns):
                b["excluded"].append(rel)
            elif f.endswith(_TEXT_OUT) and st.st_size <= 20_000:
                b["outputs"].append({"path": rel, "text": _read(p, 20_000), "mtime": st.st_mtime})
            else:
                b["other"].append(f"{rel} ({st.st_size} bytes)")
        if reasons:
            break
    if left:
        reasons.insert(0, "a review does not follow symbolic links")
    # The steps' scripts first, then the files of `codebase/`, the nearest and the newest first.
    found.sort(key=lambda x: (not _STEP_SCRIPT.fullmatch(Path(x[0]).as_posix()),
                              Path(x[0]).parts[0] != "codebase", len(Path(x[0]).parts), -x[2], x[0]))
    code, total = [], 0
    for rel, p, mtime in found:
        if len(code) >= _CODE_MAX_FILES or total >= _CODE_READ_TOTAL:
            why = (f"the run directory holds more than {_CODE_MAX_FILES} source files"
                   if len(code) >= _CODE_MAX_FILES else f"it holds more than {_CODE_READ_TOTAL} bytes of source files")
            reasons += [] if why in reasons else [why]
            left.append(rel)
            continue
        try:
            c = _read_code(p)
        except OSError as e:
            reasons += [] if "a file could not be opened" in reasons else ["a file could not be opened"]
            left.append(f"{rel} ({type(e).__name__})")
            continue
        total += c["read_bytes"]
        code.append({"path": rel, "mtime": mtime, **c})
    if left or reasons:
        b["code_not_read"] = {"files": len(left), "paths": left[:40], "why": "; ".join(reasons)}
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
    that is left out, and `also` for a file that stands for others with the same content."""
    rows = [{"path": f["path"], "chars": len(f["text"]), "shown": 0, **({"also": f["also"]} if f.get("also") else {})}
            for f in files]

    def title(f):
        return f.get("label") or f["path"]

    def cost(c, k):
        return sum(len(title(f)) + 12 + min(len(f["text"]), c) for f in files[:k])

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
        body, omitted = _cut_counted(f["text"], c, head)
        row["shown"] = len(f["text"]) - omitted
        parts.append(f"=== {title(f)} ===\n{body}")
    text = "\n\n".join(parts)
    if closing:
        text += ("\n\n" if text else "") + (f"[{len(files) - k} more file(s) not shown for space: "
                                            f"{_some([f['path'] for f in files[k:]], 8, 200)}]")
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
        """(the pieces, what each lost) with the long passages cut to `level` characters."""
        out, lost = [], []
        for i, piece in enumerate(pieces):
            lost.append(0)
            if i % 2 == 0 and len(piece) > level + 80:
                end = piece.rfind("\n", level // 2, level)
                end = level if end < 0 else end
                lost[-1] = len(piece) - end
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
        return "".join(out), sum(lost)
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
        return _cut_counted(text, n)
    left_out = sum(len(x) for x in pieces[first:last])
    start, end = "".join(out[:first]), "".join(out[last:])
    blanks = len(start) - len(start.rstrip()) + len(end) - len(end.lstrip())
    passages = sum(1 for i in range(first, last) if i % 2 == 0)
    mark = f"\n\n[... {left_out} characters of the task text are not shown here: {passages} passage(s) ...]\n\n"
    return start.rstrip() + mark + end.lstrip(), sum(lost[:first] + lost[last:]) + left_out + blanks


def _cut_task(b: dict, n: int) -> tuple:
    """(text, info) of the TASK section in at most `n` characters. The instructions the caller gave with the task
    are short and are kept (at most a quarter of the room); the task itself is cut by `_cut_passages`. `info`:
    {"chars": the characters of the task text, "omitted": those that are not shown, "shown": the others}; the lines
    that mark the cuts are counted in neither."""
    full = b["task"]
    if len(full) <= n:
        return full, {"shown": len(full), "omitted": 0, "chars": len(full)}
    main, extra = b.get("task_main", full), b.get("task_extra", "")
    tail, lost_extra = "", 0
    if extra:
        cut, lost_extra = _cut_counted(extra, max(n // 4, 80))
        tail = _TASK_EXTRA + cut
    text, lost = _cut_passages(main, max(n - len(tail), 0))
    text, lost = text + tail, lost + lost_extra
    if len(text) > n:
        text, lost = _cut_counted(full, n)
    return text, {"shown": len(full) - lost, "omitted": lost, "chars": len(full)}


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


def _cut_code(text: str, n: int, width: Optional[int] = None) -> tuple:
    """(numbered text, omitted): one script with its line numbers in at most `n` characters. Whole when it fits.
    Else its beginning (three fifths of the room) and its end are kept and one run of lines between them is left
    out, replaced by a line that names it; `omitted` is [[first, last]] of that run, 1-based ([] for a whole
    script, the whole script when `n` has no room for any of it). The run starts and ends where a function, a class
    or a block after a blank line begins, when such a place uses at least half of the room; else after a blank
    line; else at any line. `width`: the width of the line numbers, when the script goes on beyond `text`."""
    lines = text.splitlines()
    w = width or len(str(len(lines)))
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


def _not_read(not_read: dict) -> str:
    """In words: how many source files a review did not read, and why."""
    n = not_read.get("files")
    return ((f"{n} more source file(s) of the run directory were not read" if n
             else "source files of the run directory may not have been read") + f" ({not_read.get('why')})")


def _render_code(files: list, allowance: int, not_read: Optional[dict] = None) -> tuple:
    """(text, info) of the code of a review (`_order_code`: the steps' scripts, what they use, every other source
    file) in at most `allowance` characters.

    The text opens with a line that says every file is shown whole, or with the list of the line ranges that are
    not shown and the functions and classes that begin in them. When the files do not all fit:
    - the steps' scripts come first and share the room equally, the shorter ones staying whole (`_cut_code` cuts
      the others);
    - then the files a step uses, then the other source files, each whole when it fits in the room that is left;
      the first that does not fit is cut to what the others leave, and the rest of those that do not fit are not
      shown and are named.
    A file that was read in part (`_read_code`) is shown as far as it was read, and the lines beyond are listed as
    not shown. `not_read` (`collect`'s `code_not_read`) names the source files that were not read at all.

    `info`: {"shown", "omitted" (characters, with line numbers), "whole" (every line of every source file is in
    the text), "files": [{"path", "role", "lines", "chars", "shown", "omitted_lines", "also"?, "unread_bytes"?}]}."""
    if not files and not not_read:
        return "(no code)", {"shown": 0, "omitted": 0, "whole": True, "files": []}
    rows, widths, marks = [], [], []
    for c in files:
        lines = c.get("lines", len(c["text"].splitlines()))
        w = len(str(max(lines, 1)))
        unread = c.get("unread")
        mark = ""
        if unread:
            mark = (f"{'':>{w}}| ...[lines {unread[0]}-{unread[1]} of this file were not read: it holds "
                    f"{c.get('bytes')} bytes and a review reads the first {c.get('read_bytes')}]...")
        row = {"path": c["path"], "role": c.get("role", "script"), "lines": lines,
               "chars": len(number_lines(c["text"], w)), "shown": 0, "omitted_lines": []}
        if c.get("also"):
            row["also"] = list(c["also"])
        if unread:
            row["unread_bytes"] = max(int(c.get("bytes") or 0) - int(c.get("read_bytes") or 0), 0)
        rows.append(row)
        widths.append(w)
        marks.append(mark)

    def title(c):
        return c["path"] + (f" (the same content: {_some(c['also'], 6, 300)})" if c.get("also") else "")

    frames = [len(title(c)) + 12 + (len(m) + 1 if m else 0) for c, m in zip(files, marks)]

    def render(limits):
        """The text with file i in at most `limits[i]` characters (None: not shown)."""
        bodies = []
        for c, r, w, m, limit in zip(files, rows, widths, marks, limits):
            unread = c.get("unread")
            if limit is None:
                body, omitted = "", ([[1, r["lines"]]] if r["lines"] else [])
            else:
                body, omitted = _cut_code(c["text"], limit, w)
                if unread and not body:
                    omitted = [[1, r["lines"]]]
                elif unread and omitted and omitted[-1][1] >= unread[0] - 1:
                    omitted = omitted[:-1] + [[omitted[-1][0], unread[1]]]
                elif unread:
                    omitted = omitted + [list(unread)]
            r["shown"], r["omitted_lines"] = len(body), omitted
            bodies.append(body + ("\n" + m if m and body else ""))
        cut = [(c, r) for c, r in zip(files, rows) if r["omitted_lines"]]
        if not cut and not not_read:
            listing = _some([f"{r['path']} ({r['lines']} lines)" for r in rows], 40, 1200)
            opening = f"[Every script of this section is shown whole: {listing}]"
        else:
            listed = []
            for c, r in cut[:_CUT_LISTED]:
                ranges = ", ".join(f"{a}-{z}" for a, z in r["omitted_lines"])
                src = c["text"].splitlines()
                names = [m.group(1) for a, z in r["omitted_lines"] for line in src[a - 1:z]
                         for m in [_DEFINITION.match(line)] if m]
                named = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
                line = f"- {r['path']}: lines {ranges} of {r['lines']}"
                line += f" (functions and classes that begin in them: {named})" if names else ""
                line += " (the file was read in part)" if c.get("unread") else ""
                listed.append(line if len(line) <= 290 else line[:286] + "...)")
            if len(cut) > _CUT_LISTED:
                rest = [f"{r['path']} ({r['lines']} lines)" for _, r in cut[_CUT_LISTED:]]
                listed.append(f"- and lines of {len(rest)} more file(s): {_some(rest, 12, 500)}")
            if not_read:
                listed.append(f"- {_not_read(not_read)}: {_some(list(not_read.get('paths') or []), 8, 400)}")
            whole = [f"{r['path']} ({r['lines']} lines)" for r in rows if not r["omitted_lines"]]
            opening = ("[NOT ALL OF THE CODE IS SHOWN. Lines that are not shown:\n" + "\n".join(listed) + "\n"
                       + (f"Shown whole: {_some(whole, 12, 300)}\n" if whole else "")
                       + "You have not read these lines: name under `not_seen` every range a check of yours needed.]")
        shown = [f"=== {title(c)} ===\n{x}" for c, r, x in zip(files, rows, bodies) if x or not r["omitted_lines"]]
        return opening + ("\n\n" if shown else "") + "\n\n".join(shown)

    def info():
        return {"shown": sum(r["shown"] for r in rows), "omitted": sum(r["chars"] - r["shown"] for r in rows),
                "whole": not not_read and not any(r["omitted_lines"] for r in rows), "files": [dict(r) for r in rows]}

    text = render([_BIG] * len(files))
    if len(text) <= allowance:
        return text, info()
    opening_room = 500 + 300 * min(len(files), _CUT_LISTED) + (600 if len(files) > _CUT_LISTED else 0) \
        + (700 if not_read else 0)
    steps = [i for i, r in enumerate(rows) if r["role"] in ("step", "script")]
    spare = 0
    for _ in range(6):
        room = max(allowance - opening_room - spare, 0)
        limits: list = [None] * len(files)
        first: list = []

        def cost(lim):
            return sum(min(rows[i]["chars"], lim) + frames[i] for i in steps)

        if steps and cost(0) <= room:
            lo, hi = 0, max(rows[i]["chars"] for i in steps)
            while lo < hi:                              # the same room for every script, the largest that fits
                mid = (lo + hi + 1) // 2
                lo, hi = (mid, hi) if cost(mid) <= room else (lo, mid - 1)
            if lo >= 2 * _FILE_MIN or lo >= max(rows[i]["chars"] for i in steps):
                first = steps
                for i in first:
                    limits[i] = lo
                room -= cost(lo)
            # else: so many scripts that an equal share shows nothing of any; they are taken one by one, below
        waits = None                                    # the first file that does not fit whole
        for i in range(len(files)):
            if i in first:
                continue
            need = rows[i]["chars"] + frames[i]
            if need <= room:
                limits[i], room = rows[i]["chars"], room - need
            elif waits is None:
                waits = i
        if waits is not None and room - frames[waits] >= 2 * _FILE_MIN:
            limits[waits] = room - frames[waits]
        text = render(limits)
        if len(text) <= allowance:
            return text, info()
        spare += len(text) - allowance + 40
    text = render([None] * len(files))
    if len(text) > allowance:
        text = ("[NOT ALL OF THE CODE IS SHOWN: this prompt has no room for the code, nor for the list of its "
                f"{len(files)} file(s). Name the code under `not_seen`.]")
    return text, info()


def _earlier(files: list, allowance: int) -> tuple:
    """(text, info) of the earlier versions of steps' scripts (`_order_code`'s "earlier"), each as the unified diff
    that turns it into the script that replaced it: whole, as many as fit; the others are named. A diff is never
    shown in part. `info`: {"shown", "omitted", "files": [{"path", "role", "replaced_by", "lines", "chars" (of the
    diff), "shown", "omitted_lines"}]}; a version whose diff is not shown has all of its lines omitted."""
    rows, parts, used = [], [], 420
    for c in files:
        cost = len(c["diff"]) + len(c["path"]) + len(c["replaced_by"]) + 60
        show = used + cost + 260 <= allowance
        rows.append({"path": c["path"], "role": "earlier", "replaced_by": c["replaced_by"], "lines": c["lines"],
                     "chars": len(c["diff"]), "shown": len(c["diff"]) if show else 0,
                     "omitted_lines": [] if show else [[1, c["lines"]]]})
        if show:
            parts.append(f"=== {c['path']} ({c['lines']} lines), replaced by {c['replaced_by']} ===\n{c['diff']}")
            used += cost
    out = ""
    if parts:
        out = ("\n\n--- earlier versions of scripts shown above, each as the unified diff that turns it into the "
               "script that replaced it: a line with \"-\" stands in the earlier version only, a line with \"+\" in "
               "its replacement only, and every line the diff does not show is the same in both ---\n\n"
               + "\n\n".join(parts))
    hidden = [r for r in rows if not r["shown"]]
    if hidden and allowance >= 340:
        names = _some([f"{r['path']} (replaced by {r['replaced_by']})" for r in hidden], 6, 200)
        out += f"\n\n[{len(hidden)} earlier version(s) of a step's script are not shown for space: {names}]"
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


def _followup(previous: Optional[dict], allowance: int, cap: int = 8000) -> tuple:
    """(text, info) of the section of a review that follows a fix, in at most `allowance` characters (when that
    holds the section's own text and a few lines): the previous round's findings, then the delivered files as they
    were before the fix, fitted in what is left (`_fit`, files with the same content once). The findings are whole
    up to `_FINDING_MAX` characters each; when they do not fit they all get the same room, each cut in its middle
    with the cut marked. ("", None) for a first review. `info`: {"shown", "omitted", "files", "findings",
    "findings_omitted" (characters)}."""
    if not previous or not previous.get("findings"):
        return "", None
    form = WORKFLOW_YAML["review_followup"]
    frame = len(form.format(findings="", before=""))
    lines = format_findings(previous["findings"])
    room = max(allowance - frame - 60, 0)
    c = _FINDING_MAX
    if sum(min(len(x), c) + 1 for x in lines) > room:
        lo, hi = 0, _FINDING_MAX
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if sum(min(len(x), mid) + 1 for x in lines) <= room else (lo, mid - 1)
        c = lo
    cut = [_cut_counted(x, c) for x in lines]
    lost = sum(n for _, n in cut)
    findings = "\n".join(x or "[this finding is not shown for space]" for x, _ in cut)
    files = _once({p: str(t) for p, t in (previous.get("delivered") or {}).items()})
    before, rows = _fit(files, max(allowance - frame - len(findings) - 60, 0), cap)
    none = f"(not shown for space: {len(files)} file(s))" if files else "(no delivered file was recorded)"
    text = form.format(findings=findings, before=before or none)
    return text, {"shown": len(text), "omitted": sum(r["chars"] - r["shown"] for r in rows) + lost, "files": rows,
                  "findings": len(lines), "findings_omitted": lost}


def render_followup(previous: Optional[dict]) -> str:
    """The section of a review that follows a fix: the previous round's findings and the delivered files as they were
    before the fix (`previous`: {"findings": [...], "delivered": {path: text}}). "" for a first review."""
    return _followup(previous, _BIG)[0]


def _state_of(rows: list, what: str) -> str:
    """One line of the list of the parts, for files: whole, or which are cut and which are not shown."""
    if not rows:
        return "none."
    cut = [f"{r['path']} ({r['shown']} of {r['chars']} characters)" for r in rows if 0 < r["shown"] < r["chars"]]
    hidden = [r["path"] for r in rows if not r["shown"] and r["chars"]]
    if not cut and not hidden:
        return f"whole ({len(rows)} {what})."

    def some(names):
        return _some(names, 6, 500)

    return ((f"cut where marked: {some(cut)}. " if cut else "") + (f"Not shown: {some(hidden)}. " if hidden else "")
            + (f"The other {len(rows) - len(cut) - len(hidden)} whole." if len(rows) > len(cut) + len(hidden) else "")
            ).strip()


def _notice(b: dict, info: dict, limit: int = _NOTICE_MAX) -> str:
    """The list of the parts of a prompt, for the reviewer: which are whole, which are cut and where, which files
    are not shown and why. At most `limit` characters."""
    task, code, loops, earlier = info["task"], info["code"], info["transcript"], info["earlier_versions"]["files"]
    lines = ["- TASK: whole." if not task["omitted"] else
             f"- TASK: cut. {task['omitted']} of its {task['chars']} characters are not shown; each cut is marked "
             "where it was made. A definition or a requirement may stand in what is not shown: name the cut under "
             "`not_seen` when a check of yours needed it."]
    cut = [f"{r['path']} lines " + ", ".join(f"{a}-{z}" for a, z in r["omitted_lines"]) + f" of {r['lines']}"
           for r in code["files"] if r["omitted_lines"]]
    cut += [f"{r['path']} (an earlier version of {r['replaced_by']}), all {r['lines']} lines" for r in earlier
            if r["omitted_lines"]]
    not_read = b.get("code_not_read")
    if not_read:
        cut.append(_not_read(not_read))
    as_diff = [r for r in earlier if not r["omitted_lines"]]
    diffs = (f" {len(as_diff)} earlier version(s) of a step's script are shown as the diff that turns each into the "
             "script that replaced it." if as_diff else "")
    if not code["files"] and not earlier and not not_read:
        lines.append("- CODE: no script was found.")
    elif not cut:
        lines.append(f"- CODE: whole. Every line of the {len(code['files'])} script(s) is shown.{diffs}")
    else:
        lines.append("- CODE: NOT WHOLE. Not shown: " + _some(cut, 8, 900)
                     + f". The CODE section lists these ranges again.{diffs}")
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
        lines.append("- Files that add nothing to the task text shown under TASK, each listed with a note in the "
                     "place of a second copy of that text: " + _some(list(b["task_copies"]), 8, 400) + ".")
    if b.get("repeats_task"):
        lines.append("- Files that repeat the task text and add to it, shown without the repeated text: "
                     + _some(list(b["repeats_task"]), 8, 400) + ".")
    if info["inputs"]["files"]:
        lines.append("- INPUT FILES (in the run directory before the work began and unchanged since; not "
                     "deliverables): " + _state_of(info["inputs"]["files"], "file(s)"))
    if b.get("excluded"):
        lines.append("- Left out by the caller's setting, not shown: " + _some(list(b["excluded"]), 8, 400) + ".")
    if info.get("previous_round"):
        prev = info["previous_round"]
        lines.append("- THE PREVIOUS REVIEW ROUND: its findings are "
                     + (f"cut where marked ({prev['findings_omitted']} characters are not shown)"
                        if prev.get("findings_omitted") else "whole")
                     + "; delivered files before the change: " + _state_of(prev["files"], "file(s)"))
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit - 60] + "\n[... the list is longer than shown]"


def build(b: dict, budget: int = BUDGET["small"], max_findings: int = MAX_FINDINGS,
          previous: Optional[dict] = None, reserve: int = 0) -> tuple:
    """(prompt, shown): the reviewer's prompt within `budget` characters, of which `reserve` are kept free (for the
    note of a second attempt), and the record of what it shows.

    The code is placed first and whole: the newest script of every step, the files those use, every other source
    file of the run directory (`_order_code`). Every other part starts at the size it would like and gives up
    space in this order, each down to a floor before the next one is touched, and all of them down to a second,
    lower floor before a line of that code is left out:
    1. the files that were in the run directory before the work began (to nothing);
    2. the small output files and the loop transcripts (to nothing);
    3. the output of the final run of each step's script (the floor keeps its end);
    4. the earlier versions of steps' scripts, which are history and are shown as diffs (`_earlier`; to nothing);
    5. the task (`_cut_task`: its long passages first; the floor keeps the statement);
    6. the section of the previous round, the delivered files, and the engineers' accounts and reports.
    Only then is the code cut (`_render_code`: the steps' scripts last), and the prompt says which lines are
    missing. Room that is left when everything has its size goes to the delivered files, then to those of the
    previous round, which are otherwise shown in at most 8,000 characters each.

    `shown`: {"budget_chars", "chars", "code_whole", "omitted_code": [{"path", "lines": [[first, last]],
    "of_lines", "replaced_by"?, "unread_bytes"?}], "code_not_read"?, "task_cut", "task_omitted_chars", "parts":
    {name: {"shown", "omitted", ...}}, "task_copies", "repeats_task", "not_delivered": {"inputs", "excluded"}},
    and, when code was left out that a larger budget would show, "whole_code_needs_chars": a budget that shows all
    of it. `code_whole` is true only when every line of every source file of the run directory is in the prompt
    (an earlier version of a step's script: its whole diff). `shown` and `omitted` of a part are characters of
    the part as it would be shown whole."""
    head = WORKFLOW_YAML["review"].format(max=max_findings)
    room = max(budget - reserve, 0)
    code = [c for c in b["code"] if c.get("role") != "earlier"]
    earlier = [c for c in b["code"] if c.get("role") == "earlier"]
    not_read = b.get("code_not_read")
    rows = _loop_rows(b["work_dir"])
    logs = _run_logs(b["work_dir"])
    other = _some(list(b["other"]), 60, _OTHER_MAX) or "none"
    reports = b["reports"][:8]
    follows = bool(previous and previous.get("findings"))
    if follows:
        # The record of the round before may hold files that add nothing to the task text: shown as now (`as_shown`).
        norms = _norm(b["task"]), _norm(b.get("task_main", b["task"]))
        previous = {**previous, "delivered": {path: as_shown(str(text), *norms)[1]
                                              for path, text in (previous.get("delivered") or {}).items()}}
    frame = len(WORKFLOW_YAML["review_followup"].format(findings="", before="")) if follows else 0

    def share(x):
        return int(room * x)

    # name: (how it is rendered in a number of characters, its two floors); every part would like all it can take.
    parts = {
        "inputs": (lambda a: _fit(b.get("inputs") or [], min(a, share(0.15)), 8000), 0, 0),
        "outputs": (lambda a: _fit(b["outputs"], min(a, share(0.2)), 3000), 0, 0),
        "transcript": (lambda a: _loops(rows, a), 0, 0),
        "run_logs": (lambda a: _fit(logs, min(a, share(0.2)), 6000, head=1 / 4), share(0.04), share(0.015)),
        "earlier_versions": (lambda a: _earlier(earlier, a), 0, 0),
        "task": (lambda a: _cut_task(b, a), share(0.2), share(0.08)),
        "previous_round": (lambda a: _followup(previous, min(a, share(0.25))),
                           max(share(0.08), frame + 900) if follows else 0,
                           max(share(0.04), frame + 500) if follows else 0),
        "delivered": (lambda a: _fit(b["delivered"], min(a, share(0.3)), 8000), share(0.08), share(0.03)),
        "reports": (lambda a: _fit(reports, min(a, share(0.15)), 6000), share(0.05), share(0.02)),
        "code": (lambda a: _render_code(code, a, not_read), 0, 0),
    }
    liked = {name: fn(_BIG) for name, (fn, _, _) in parts.items()}

    def allocate(notice_room):
        """(texts, info, the budget that would hold all of the code) with `notice_room` characters kept for the
        list of the parts."""
        texts = {name: x[0] for name, x in liked.items()}
        info = {name: x[1] for name, x in liked.items()}
        fixed = len(head) + notice_room + _FRAME + len(other)
        # The second floors of the other parts take at most 0.185 of a budget (and the section of a previous
        # round its own text): this one holds them and the code. With earlier versions, which give way before
        # the task does, it also holds the task and the parts after it at the size they would like.
        base = (len(head) + _NOTICE_MAX + _FRAME + len(other) + len(texts["code"])
                + (frame + 500 if follows else 0))
        enough = int(base / 0.8) + 1
        if earlier:
            wide = (len(b["task"]) + len(_followup(previous, _BIG)[0]) + len(_fit(b["delivered"], _BIG, 8000)[0])
                    + len(_fit(reports, _BIG, 6000)[0]))
            enough = max(enough, int((base + len(texts["earlier_versions"]) + wide) / 0.96) + 1)

        def over():
            return fixed + sum(len(x) for x in texts.values()) - room

        for floor in (1, 2):
            for name in parts:
                if name == "code" or over() <= 0:
                    continue
                now = len(texts[name])
                target = max(min(now, parts[name][floor]), now - over())
                if target < now:
                    texts[name], info[name] = parts[name][0](target)
        if over() > 0:
            texts["code"], info["code"] = parts["code"][0](max(len(texts["code"]) - over(), 0))
            for _ in range(3):
                # A cut keeps room for the list of what it left out; what that list did not take goes back.
                if info["code"]["whole"] or -over() < 200:
                    break
                wider = parts["code"][0](len(texts["code"]) - over())
                if len(wider[0]) > len(texts["code"]) - over() or len(wider[0]) <= len(texts["code"]):
                    break
                texts["code"], info["code"] = wider
        # Room that nothing asked for: the delivered files, then those of the previous round, beyond their cap.
        if -over() > 400 and any(r["shown"] < r["chars"] for r in info["delivered"]):
            wider = _fit(b["delivered"], len(texts["delivered"]) - over() - 200, _BIG)
            if len(wider[0]) <= len(texts["delivered"]) - over():
                texts["delivered"], info["delivered"] = wider
        if follows and -over() > 400 and any(r["shown"] < r["chars"] for r in info["previous_round"]["files"]):
            wider = _followup(previous, len(texts["previous_round"]) - over() - 200, _BIG)
            if len(wider[0]) <= len(texts["previous_round"]) - over():
                texts["previous_round"], info["previous_round"] = wider
        for name in ("inputs", "outputs", "run_logs", "delivered", "reports"):
            files = info[name]
            info[name] = {"shown": sum(r["shown"] for r in files),
                          "omitted": sum(r["chars"] - r["shown"] for r in files), "files": files}
        info["instructions"] = {"shown": len(head), "omitted": 0}
        return texts, info, enough + reserve

    texts, info, enough = allocate(_NOTICE_MAX)
    notice = _notice(b, info)
    if any(texts[name] != liked[name][0] for name in parts) and len(notice) + 400 < _NOTICE_MAX:
        # Something gave up space while the list of the parts is shorter than the room kept for it: once more,
        # with the room the list takes.
        texts, info, enough = allocate(len(notice) + 400)
        notice = _notice(b, info, len(notice) + 400)
    tr = "\n\n".join(x for x in (texts["transcript"], texts["run_logs"]) if x)
    prompt = (f"{head}\n\n##### WHAT THIS PROMPT SHOWS #####\n{notice}\n\n##### TASK #####\n{texts['task']}\n\n"
              f"##### CODE (line numbers added) #####\n{texts['code']}{texts['earlier_versions']}\n\n"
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
    omitted = [{"path": r["path"], "lines": r["omitted_lines"], "of_lines": r["lines"],
                **{k: r[k] for k in ("replaced_by", "unread_bytes") if r.get(k)}}
               for r in info["code"]["files"] + info["earlier_versions"]["files"] if r["omitted_lines"]]
    shown = {"budget_chars": budget, "chars": len(prompt),
             "code_whole": info["code"]["whole"] and not omitted and not not_read, "omitted_code": omitted,
             "task_cut": bool(info["task"]["omitted"]), "task_omitted_chars": info["task"]["omitted"],
             "parts": info,
             "task_copies": list(b.get("task_copies") or []), "repeats_task": list(b.get("repeats_task") or []),
             "not_delivered": {"inputs": [f["path"] for f in b.get("inputs") or []],
                               "excluded": list(b.get("excluded") or [])}}
    if reserve:
        shown["reserved_chars"] = reserve
    if not_read:
        shown["code_not_read"] = dict(not_read)
    if not shown["code_whole"] and not not_read and not any(c.get("unread") for c in b["code"]):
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


# What makes a text under `not_seen` read like a finding and not like the name of a part: an equals sign (an equation,
# an assignment), or a word that states a fault. Braces that read like an object do too (`_object_braces`).
_STATES_A_FAULT = re.compile(
    r"=|\b(wrong(ly)?|incorrect(ly)?|inverted|swapped|mistake\w*|bug|should|instead of|contradict\w*|mismatch\w*|"
    r"inconsisten\w*|double[- ]count\w*|applied twice|off by|overestimat\w*|underestimat\w*|violat\w*)\b", re.I)


def finding_candidates(not_seen: list) -> list:
    """The texts of an ok block's `not_seen` that say more than which part was not shown: they read like a
    finding (`_STATES_A_FAULT`, or braces that read like an object). The list is for naming parts, and a problem
    written there was given no title, no evidence and no check step: it is recorded as a candidate, and the ok
    that carries it is never the ok of a full review. A text that only names a part holds none of these signs;
    one that is taken for a candidate by mistake changes the record's wording, not the verdict."""
    return [x for x in not_seen if _STATES_A_FAULT.search(x) or _object_braces(x, len(x))]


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
    "malformed_entries": n}, with "not_seen": [...] when the block names parts the reviewer was not shown and
    "finding_candidates": [...] when texts of an ok block's `not_seen` read like findings (`finding_candidates`),
    or None for a reply that cannot be used, and `why` then says what is wrong with it.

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
    candidates = finding_candidates(unseen) if verdict == "ok" else []
    return {"verdict": verdict, "findings": findings, "malformed_entries": malformed,
            **({"not_seen": unseen} if unseen else {}),
            **({"finding_candidates": candidates} if candidates else {})}, ""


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
    that holds all of the code (None when no budget does: a file was read in part, or files were not read),
    "with": [{"budget_chars", "how", "model"?}], "note"}. `with` lists the fallback
    model, when its budget is larger and shows every line, and the large budget likewise. Nothing is called: the
    record says what a caller can do. Never raises."""
    options: list = []
    try:
        def whole(chars):
            return build(bundle, chars, previous=previous, reserve=RETRY_ROOM)[1]["code_whole"]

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
                + (f": a prompt of about {needs} characters would" if needs else
                   ": source files were read in part or not at all (their size or their number is above what a "
                   "review reads)"))
    return {"needs_chars": needs, "with": options,
            "note": f"the prompt had {used['budget_chars']} characters; {note}"}


def fallback_model(ctx, model_name: str) -> Optional[str]:
    """The model a failed review falls back to: `review_fallback_model`, else the engineer's; None when that is the
    review's own model."""
    fb = getattr(ctx, "review_fallback_model", None) or getattr(ctx, "engineer_model", None)
    return fb if fb and fb != model_name else None


def _attempt(kind: str, model_name: str, prompt: str, timeout_s: Optional[float], no_thinking: bool = False,
             fast_failover: bool = False):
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
    With `fast_failover` (the review has a fallback model), a failure to reach the model's endpoint
    (`llms.connection_failure`) is not sent again: it opens the endpoint's breaker (`llms.breaker_report`) and the
    attempt fails at once (`not_resent` says why), so the fallback answers. Every outcome reaches the breaker.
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
                out = llms.invoke_once(client, [HumanMessage(prompt)], config={"tags": ["independent_review"]})
                llms.breaker_report(model_name)
                return out
            except Exception as e:  # noqa: BLE001 - sent again or raised, below
                unreachable = llms.breaker_report(model_name, e)
                why = llms.resend_reason(e)
                if why is None or gave_up.is_set():
                    raise
                if unreachable and fast_failover:
                    live["not_resent"] = (f"its endpoint was not reached ({_redact(unreachable)[:200]}); the "
                                          "fallback model answers instead")
                    live["unreachable"] = True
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
        if live.get("unreachable"):
            rec["unreachable"] = True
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


def _log_failover(work_dir, failover: dict) -> None:
    """One line of `logs/model_failover.jsonl`: the time, the role, the model asked, the model used, the endpoint and
    why. Never raises."""
    try:
        logs = Path(work_dir) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with open(logs / "model_failover.jsonl", "a") as fh:
            fh.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "role": "reviewer", **failover},
                                default=str) + "\n")
        print(f"[independent_review] {failover['asked']} → {failover['used']}: {failover['why']}",
              file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - a record, never a cause of failure
        pass


def review_once(work_dir, ctx, model_name: Optional[str] = None, previous: Optional[dict] = None) -> dict:
    """One review: collect, render (with the previous round's findings and delivered files when it follows a fix),
    then up to three attempts, stopping at the first reply that can be used (`read_reply`):

    1. "configured": the review model;
    2. "thinking_off": the same model with the registry's `no_thinking` fields (when it has them) and the
       `review_retry` instruction, to reply with the findings block alone (`_same_model_again` says when);
    3. "fallback": `fallback_model`, with the prompt rendered for its context window.

    The record: `model` (the review model), `verdict` ("ok", "findings", or "no_verdict" when every attempt failed),
    `findings`, `malformed_entries` (entries of the findings block that were not findings, when there were any),
    `verdict_model` (the model whose reply gave the verdict, else None; the configured one is `model`), `failover`
    ({"asked", "used", "endpoint", "why"}, when the review model's endpoint was not reached or its breaker was open
    and the fallback was asked at once; also a line of `logs/model_failover.jsonl`), `breaker_probe` (when this
    review's call decided whether a not-reached endpoint serves again), `attempts` (how many), `attempt_records`
    (one per attempt, see `_attempt`), `prompt_chars` and `prompt` (the budget and what the prompt shows of every
    part, see `build`: those of the attempt that gave the verdict, else of the first; when the fallback model was
    sent a prompt of its own, every attempt record holds the `prompt` it was sent), `seconds`, `reply` (of the
    attempt that gave the verdict, else the last reply that was not empty), and `error` (every failure, in order)
    when there is no verdict. Every prompt keeps `RETRY_ROOM` characters of its budget free, and the note of the
    second attempt fits in them. With a verdict the record also says how much the reviewer saw:
    - `partial_code`: the prompt of the attempt that gave the verdict did not hold every line of every source
      file of the run directory; then `omitted_code` ([{"path", "lines", "of_lines"}]), `code_not_read` (when
      source files were not read at all) and `whole_code` (`_whole_code`: what would show all of it);
    - `task_cut`: that prompt left out part of the task text; then `task_omitted_chars` of `task_chars`. Which
      passage of a task states a definition or a requirement cannot be told from its form, so any cut counts;
    - `not_seen`: the parts the reviewer says it needed and was not shown, when it names any, and
      `finding_candidates`: those of its texts that read like a finding (`finding_candidates`);
    - `partial`: any of the three. A verdict "ok" with `partial` true is not the ok of a full review.
    Replies and exception texts are redacted. Never raises."""
    from cmbagent_lg.self_debug.loop_engineer import redact

    model_name = model_name or getattr(ctx, "review_model", None) or ctx.engineer_model
    rec: dict = {"model": model_name, "verdict": NO_VERDICT, "findings": [], "verdict_model": None, "attempts": 0,
                 "attempt_records": []}
    t0 = time.time()
    timeout_s = _call_timeout(ctx)

    def prompt_for(model):
        size = prompt_budget(ctx, model)
        text, shown = build(bundle, size["chars"], previous=previous, reserve=RETRY_ROOM)
        return redact(text), {"budget": size["budget"], "context_tokens": size["context_tokens"], **shown}

    try:
        bundle = collect(work_dir, ctx)
        prompt, shown = prompt_for(model_name)
        rec.update(prompt_chars=len(prompt), prompt=shown)
    except Exception as e:  # noqa: BLE001 - a review that cannot be prepared has no verdict; it is never fatal
        rec.update(error=f"{type(e).__name__}: {_redact(e)[:300]}", seconds=round(time.time() - t0, 1))
        return rec

    parsed, text = None, ""

    def attempt(kind, model, text_in, no_thinking=False, fast_failover=False):
        nonlocal text
        a, got = _attempt(kind, model, text_in, timeout_s, no_thinking=no_thinking, fast_failover=fast_failover)
        text = a.pop("_text", "") or text
        rec["attempt_records"].append(a)
        rec["attempts"] = len(rec["attempt_records"])
        if a.get("failure"):
            print(f"[independent_review] attempt {rec['attempts']} ({kind}, {model}) failed after "
                  f"{a.get('seconds')} s: {a['failure']}" + (f" ({a['detail']})" if a.get("detail") else ""),
                  file=sys.stderr, flush=True)
        return a, got

    from cmbagent_lg import llms

    fb_ready = fallback_model(ctx, model_name)
    gate, info = llms.breaker_admit(model_name, getattr(ctx, "model_breaker_cooldown_s", None)) if fb_ready \
        else ("closed", {})
    if gate == "open":
        # The endpoint was not reached a moment ago: the fallback answers until the cool-down ends.
        first = {"kind": "configured", "model": model_name, "seconds": 0.0, "requests": 0, "failure": "skipped",
                 "detail": (f"its endpoint {info['endpoint']} was not reached {info['open_s']:.0f} s ago "
                            f"({_redact(info.get('error'))[:200]}); not called until the cool-down ends")}
        rec["attempt_records"].append(first)
        rec["attempts"] = 1
        parsed = None
        rec["failover"] = {"asked": model_name, "used": fb_ready, "endpoint": info["endpoint"],
                           "why": "circuit open: " + first["detail"]}
    else:
        first, parsed = attempt("configured", model_name, prompt, fast_failover=bool(fb_ready))
        if first.get("unreachable"):
            rec["failover"] = {"asked": model_name, "used": fb_ready, "endpoint": llms.endpoint_key(model_name),
                               "why": first.get("not_resent")}
        if gate == "probe":
            rec["breaker_probe"] = {"endpoint": info.get("endpoint"), "answered": not first.get("unreachable")}
    if parsed is None and _same_model_again(first, model_name):
        why = _WHY[first["failure"]]
        if first["failure"] == "no_findings_block":
            why += f": {first.get('detail') or 'it holds no JSON object with a `findings` list'}."
        # The note fits in the room every prompt keeps free for it.
        why = _cut(why, RETRY_ROOM - len(WORKFLOW_YAML["review_retry"].format(why="")) - 2)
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
    if rec.get("failover"):
        _log_failover(work_dir, rec["failover"])
    if parsed is not None:
        rec.update(verdict=parsed["verdict"], findings=parsed["findings"],
                   verdict_model=rec["attempt_records"][-1]["model"])
        if parsed.get("malformed_entries"):
            rec["malformed_entries"] = parsed["malformed_entries"]
        last = rec["attempt_records"][-1]
        if last.get("prompt"):
            # The fallback answered on a prompt of its own: the review's record describes that one, and the
            # attempts before it keep the description of theirs.
            for a in rec["attempt_records"][:-1]:
                a.update(prompt_chars=len(prompt), prompt=shown)
            rec.update(prompt_chars=last["prompt_chars"], prompt=last["prompt"])
        used = rec["prompt"]
        rec["partial_code"] = not used["code_whole"]
        if rec["partial_code"]:
            rec.update(omitted_code=used["omitted_code"],
                       whole_code=_whole_code(bundle, ctx, model_name, used, previous))
            if used.get("code_not_read"):
                rec["code_not_read"] = used["code_not_read"]
        rec["task_cut"] = bool(used.get("task_cut"))
        if rec["task_cut"]:
            rec.update(task_omitted_chars=used["task_omitted_chars"], task_chars=used["parts"]["task"]["chars"])
        if parsed.get("not_seen"):
            rec["not_seen"] = parsed["not_seen"]
        if parsed.get("finding_candidates"):
            rec["finding_candidates"] = parsed["finding_candidates"]
        rec["partial"] = rec["partial_code"] or rec["task_cut"] or bool(parsed.get("not_seen"))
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


def backup_outputs(work_dir, name: str) -> dict:
    """Copy the outputs a step may change (`_covered_files`) to `logs/<name>/` with the list of them, so the run
    directory can be made equal to them again if the step fails. {"files": n} or {"skipped": why} (more than
    `_BACKUP_MAX_BYTES`, or a copy that failed).

    A copy an earlier pass left under the same name is removed first, and `list.json` is written last: a directory
    with a `list.json` is then a whole copy taken by the call that wrote it, never an earlier pass's list over a copy
    that was stopped half way."""
    wd = Path(work_dir)
    files = _covered_files(wd)
    total = sum(p.stat().st_size for p in files)
    if total > _BACKUP_MAX_BYTES:
        return {"skipped": f"the outputs hold {total} bytes, more than the {_BACKUP_MAX_BYTES} a backup may take"}
    dest = wd / "logs" / name
    try:
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        elif dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        for p in files:
            target = dest / "files" / p.relative_to(wd)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
        (dest / "list.json").write_text(json.dumps(sorted(str(p.relative_to(wd)) for p in files)))
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)
        return {"skipped": f"the backup failed: {e}"}
    return {"files": len(files)}


def _backup_outputs(work_dir, k: int) -> dict:
    """The backup taken before review step K (`logs/pre_review_K/`, `backup_outputs`); the step is not inserted when
    it is skipped."""
    return backup_outputs(work_dir, f"pre_review_{k}")


def _same_content(a: Path, b: Path) -> bool:
    try:
        return a.is_file() and b.is_file() and a.stat().st_size == b.stat().st_size and filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def restore_outputs(work_dir, name: str) -> dict:
    """Make the outputs equal to the backup in `logs/<name>/`: put back every backed-up file whose content differs and
    remove every covered file that was not there then. A file whose content equals the backup is left alone (a caller
    may have made it read-only), and a file that cannot be written or removed is recorded, not fatal: one read-only
    task file ended a run's graph with a PermissionError. {"restored": n, "unchanged": n, "removed": [paths],
    "errors": [{"path", "error"}] when any}, or {"error": why} without a usable backup."""
    wd = Path(work_dir)
    src = wd / "logs" / name
    try:
        listed = set(json.loads((src / "list.json").read_text()))
    except (OSError, ValueError) as e:
        return {"error": f"no usable backup ({e})"}
    removed, errors = [], []
    for p in _covered_files(wd):
        rel = str(p.relative_to(wd))
        if rel not in listed:
            try:
                p.unlink(missing_ok=True)
                removed.append(rel)
            except OSError as e:
                errors.append({"path": rel, "error": f"{type(e).__name__}: {e}"})
    n = unchanged = 0
    for rel in sorted(listed):
        b = src / "files" / rel
        if not b.is_file():
            continue
        target = wd / rel
        if _same_content(b, target):
            unchanged += 1
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(b, target)
            n += 1
        except OSError as e:
            errors.append({"path": rel, "error": f"{type(e).__name__}: {e}"})
    out = {"restored": n, "unchanged": unchanged, "removed": removed}
    if errors:
        out["errors"] = errors
        print(f"[independent_review] {len(errors)} file(s) could not be put back from {name}: "
              + "; ".join(f"{x['path']} ({x['error']})" for x in errors[:5]), file=sys.stderr, flush=True)
    return out


def _restore_outputs(work_dir, k: int) -> dict:
    """Make the outputs equal to the backup taken before review step K (`restore_outputs`)."""
    return restore_outputs(work_dir, f"pre_review_{k}")


# ── a run resumed around the review ──────────────────────────────────────
#
# The graph state ends with its process. A caller that resumes a run seeds the plan, the outcomes and the summaries
# of the completed steps and names the step to start at; what the review had done by then is read from what it left
# in the run directory: the fix steps in the plan, `logs/review_round_K.json` and the copies `logs/pre_review_K/`.
#
# A record, a copy or a fix step is of this pass only while the steps it was made after stay as they are. An invoke
# that starts at step S runs S and the steps after it again: a review made after step S or a later one read outputs
# that are about to be replaced, so its record and its copy are moved aside and its fix step leaves the plan
# (`_drop_later_rounds`). What stays was made after a step before S. A fix step then starts from its copy only when
# the state names its round (`fix_copy_round`): the copy was taken by the review node in this invoke, or the invoke
# starts at that step or puts it back, with a copy that is that round's (`copy_of_round`).


def fix_round(plan, n: int) -> int:
    """The review round whose findings the fix step at plan position `n` checks: the review steps of the plan up to
    and including it. The copy of the outputs taken before that step is `logs/pre_review_<round>/`."""
    return sum(1 for s in plan.sub_tasks[:n] if getattr(s, "kind", None) == "review")


def _round_record(logs: Path, k: int) -> Optional[dict]:
    try:
        rec = json.loads((logs / f"review_round_{k}.json").read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def copy_of_round(work_dir, k: int, after_step: int) -> Optional[tuple]:
    """None when `logs/pre_review_K/` is the copy of the outputs taken for the fix step of review round `k`, made
    after step `after_step`; else (kind, why) it cannot be taken for that. The kind is "none" when there is no whole
    copy (its `list.json`, written last, is missing: the round was stopped before the copy was whole, so its fix step
    cannot have started) and "other" when there is a whole copy that is not shown to be this round's.

    The round writes its record, then takes the copy, then notes the copy in the record (`outputs_copy`). So a whole
    copy is that round's when the round's record, a review after that step, notes it or, for a record written
    before the note existed, is not newer than the copy's `list.json`. Such a record that a failed fix step wrote to
    afterwards (`after_failed_fix`) is newer than the copy for that reason, and the step it names ran from the copy.
    A copy an earlier pass left, under a record this pass wrote before it was stopped, fails the test: restored, it
    would put that pass's outputs over this one's. So does the round's own copy in a directory whose files lost their
    times (a copy of the run directory): the two cannot be told apart, and neither is assumed."""
    from cmbagent_lg.workflow import fix_guard

    logs = Path(work_dir) / "logs"
    name = f"logs/pre_review_{k}/"
    if k not in fix_guard.copies(work_dir):
        return "none", f"{name} holds no complete copy of the outputs from before it"
    rec = _round_record(logs, k)
    if rec is None:
        return "other", (f"logs/review_round_{k}.json is missing or unreadable, so nothing shows that {name} was "
                         "taken for this round and not by an earlier pass")
    if rec.get("after_step") != after_step:
        return "other", (f"logs/review_round_{k}.json is of a review after step {rec.get('after_step')}, not after "
                         f"step {after_step}, so {name} is not the copy of the outputs from before this step")
    if rec.get("outputs_copy") or rec.get("after_failed_fix"):
        return None
    try:
        older = (logs / f"pre_review_{k}" / "list.json").stat().st_mtime_ns < \
            (logs / f"review_round_{k}.json").stat().st_mtime_ns
    except OSError as e:
        return "other", f"{name} could not be compared with the round's record ({e})"
    if older:
        return "other", (f"{name}list.json is older than logs/review_round_{k}.json, and the round takes its copy "
                         "after it writes its record: either an earlier pass left this copy and the round was "
                         "stopped before it took its own, or the files' times were changed since (a copied run "
                         "directory)")
    return None


def before_fix_step(work_dir, plan, n: int) -> dict:
    """Called before the fix step at plan position `n` starts, when its round's copy belongs to this pass (the state's
    `fix_copy_round`): the outputs are made equal to the copy taken before it (`restore_outputs` of `pre_review_K`, K
    from `fix_round`). In a run that goes from the review to the step nothing differs from the copy and nothing is
    changed; in a run that was stopped inside the step and is resumed at it, what the stopped step had written or
    removed is undone, so a fix step never starts from a half-applied fix. `restore_outputs`'s result with "round";
    {"round", "error": why} when the copy is not that round's (`copy_of_round`): the step must not run, nothing shows
    which version the outputs are."""
    k = fix_round(plan, n)
    no_copy = copy_of_round(work_dir, k, n - 1)
    if no_copy:
        return {"round": k, "error": no_copy[1]}
    res = restore_outputs(work_dir, f"pre_review_{k}")
    if "error" not in res and (res.get("restored") or res.get("removed")):
        print(f"[independent_review] step {n} checks the findings of review {k}: the outputs were made equal to the "
              f"copy taken before it ({res['restored']} file(s) put back, {len(res['removed'])} removed)",
              file=sys.stderr, flush=True)
    return {"round": k, **res}


def _aside(logs: Path, paths: list) -> Optional[Path]:
    """Move `paths` (files or directories of `logs/`) to a new `logs/earlier_run_<time>/`, never onto something set
    aside before. The directory, or None when nothing was moved. Nothing is deleted."""
    if not paths:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest, i = logs / f"earlier_run_{stamp}", 1
    while any((dest / p.name).exists() for p in paths):
        i += 1
        dest = logs / f"earlier_run_{stamp}_{i}"
    moved = 0
    for p in paths:
        try:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest / p.name))
            moved += 1
        except OSError as e:
            print(f"[independent_review] could not set aside {p.name}: {e}", file=sys.stderr, flush=True)
    return dest if moved else None


def _drop_later_rounds(state, ctx) -> dict:
    """At the first step of an invoke that starts at step S: what the review left for a step that now runs again is
    not this pass's.

    - A fix step after position S leaves the plan, and the run record is written without it. The step before it runs
      again in this invoke, so its findings describe outputs that will be replaced, and its copy `pre_review_K` holds
      them: run as it stood, the step restored that copy over the new outputs, or checked findings on code that had
      changed. The review is made again after the last engineer step, as in a first pass. The script and logs the
      step left under its number are moved aside (`nodes._set_aside_interrupted`), so the review made again does not
      read its script as this pass's code.
    - A round record of a review after step S or a later one, and every copy `pre_review_K` that is neither that of a
      fix step the plan keeps nor that of the round due next, when its record is of a review before S with findings
      to apply (the step `at_resume` may put back), are moved to `logs/earlier_run_<time>/`. The copies left are
      then those of this pass's rounds, which is what the choice of a version after a failed fix step and the check
      for lost numbers read them as (`fix_guard`).

    A fix step at position S itself stays: the invoke starts at it, and nothing before it runs again. The state update
    ({} when the plan is unchanged)."""
    plan, s = state.get("plan"), int(state.get("step_index", 1) or 1)
    if plan is None or not state.get("work_dir"):
        return {}
    tasks = list(plan.sub_tasks)
    dropped = [i for i, t in enumerate(tasks, 1) if i > s and getattr(t, "kind", None) == "review"]
    kept_rounds = sum(1 for i, t in enumerate(tasks, 1) if i <= s and getattr(t, "kind", None) == "review")
    logs = Path(state["work_dir"]) / "logs"
    stale, valid = [], set(range(1, kept_rounds + 1))
    for p in sorted(logs.glob("review_round_*.json")) if logs.is_dir() else []:
        tail = p.stem.rsplit("_", 1)[1]
        rec = _round_record(logs, int(tail)) if tail.isdigit() else None
        after = rec.get("after_step") if rec else None
        if not isinstance(after, int) or isinstance(after, bool):
            continue
        if after >= s:
            stale.append(p)
        elif int(tail) == kept_rounds + 1 and rec.get("verdict") == "findings" and not rec.get("not_applied"):
            valid.add(int(tail))
    for p in sorted(logs.glob("pre_review_*")) if logs.is_dir() else []:
        tail = p.name.rsplit("_", 1)[1]
        if tail.isdigit() and int(tail) not in valid:
            stale.append(p)
    dest = _aside(logs, stale)
    if dest is not None:
        print(f"[independent_review] started at step {s}: {len(stale)} review record(s) and cop(ies) of the outputs "
              f"that are not of a review this pass keeps (made after step {s} or a later one, which runs again, or "
              f"left without such a record) moved to logs/{dest.name}/", file=sys.stderr, flush=True)
    if not dropped:
        return {}
    new_plan = plan.model_copy(update={"sub_tasks": [t for i, t in enumerate(tasks, 1) if i not in dropped]})
    _checkpoint_plan(state, ctx, new_plan)
    from cmbagent_lg.deep_research.nodes import _set_aside_interrupted

    for i in dropped:
        _set_aside_interrupted(state["work_dir"], i)
    print(f"[independent_review] started at step {s}: plan step(s) {', '.join(str(i) for i in dropped)} checked the "
          "findings of a review an earlier pass made; the steps before them run again, so those findings are of "
          "outputs that will be replaced, and the step(s) were taken out of the plan. The review is made again after "
          "the last engineer step", file=sys.stderr, flush=True)
    return {"plan": new_plan}


def at_start(state, runtime) -> dict:
    """The state update the first step of an invoke makes before it runs (`deep_research.nodes.run_step`):

    - what an earlier pass's review left for steps that run again is set aside (`_drop_later_rounds`);
    - a fix step the invoke starts at is one the run was stopped in: its round is named (`fix_copy_round`), so it
      starts from the copy taken before it;
    - a run that starts from seeded outcomes settles what it owes the review (`at_resume`).

    Two keys are for the caller alone and are not state: `resume_halt` (why no step may start: the outputs may hold a
    half-applied fix and the step that checks the findings could not be put back) and `resume_review_made` (a review
    call was made, which took time). Never raises."""
    out: dict = {}
    try:
        out.update(_drop_later_rounds(state, runtime.context))
    except Exception as e:  # noqa: BLE001 - a record and a check, never a cause of failure
        print(f"[independent_review] the earlier pass's review files were not set aside ({type(e).__name__}: "
              f"{_redact(e)[:300]})", file=sys.stderr, flush=True)
    state = {**state, **out}
    try:
        plan, s = state.get("plan"), int(state.get("step_index", 1) or 1)
        if plan is not None and 1 <= s <= len(plan.sub_tasks) and getattr(plan.sub_tasks[s - 1], "kind", None) == "review":
            out["fix_copy_round"] = fix_round(plan, s)
    except Exception:  # noqa: BLE001
        pass
    if state.get("step_outcomes"):
        out.update(at_resume(state, runtime))
    return out


# An outcome with one of these was settled by the pass that wrote it: no review is made for it at a resume. A step the
# workflow deadline cut is among them: the review node makes no review after one (`_independent_review`).
_SETTLED = ("review_step_failed", "review_unavailable", "review_skipped", "review_findings_unapplied", "deadline_cut")


def at_resume(state, runtime) -> dict:
    """The state update a run owes the review when it starts from seeded outcomes and no count of the reviews done
    (a resume), before its first step. Nothing when the step to start at is not the one after the last engineer step
    with reviews left (`_due`), or when the pass that wrote the last outcome settled its reviews (`_SETTLED`).
    Otherwise round K, the first one the plan holds no fix step for, was due after the last completed step, and its
    record says how far it got:

    - no record (the run was stopped before the review, or during its calls): the review is made now, as the node
      makes it, so a fix step it inserts is the step that runs next (`resume_review_made`);
    - findings, the round's copy `logs/pre_review_K/` (`copy_of_round`), and no fix step in the plan (a run record
      written before the step was inserted, or a plan the caller took from elsewhere): the fix step is put back from
      the record's `findings_sent` and the run record written; `before_fix_step` then makes the outputs equal to the
      copy;
    - findings and no whole copy: the run was stopped before the copy was whole, so the fix step never started; the
      round is recorded as not applied and the run goes on with the outputs as the review read them;
    - findings and a whole copy that is not shown to be the round's (`copy_of_round`, "other"): the fix step may or
      may not have started, and the copy may or may not hold this pass's outputs. Neither is guessed: no step starts
      (`resume_halt`), and the reason says what to change for either case;
    - any other record (ok, no verdict, skipped, not applied, or a record of another step): the round is settled.

    Never raises. An error while this is settled is no reason to stop a run whose outputs are as an accepted step left
    them. They may not be when the round due has a record and a copy directory: its fix step may have started and
    been stopped, and a report written then would be written over a half-applied fix. In that case the error comes
    back as `resume_halt` as well, and the caller starts no step."""
    try:
        return _at_resume(state, runtime)
    except Exception as e:  # noqa: BLE001 - the review is a record and a check, never a cause of failure
        what = f"{type(e).__name__}: {_redact(e)[:300]}"
        k = _round_with_a_copy(state)
        if k is None:
            print(f"[independent_review] the review's state could not be read at the resume ({what}); the run goes "
                  "on from the seeded state", file=sys.stderr, flush=True)
            return {}
        return {"resume_halt": (
            f"review {k} left a record and a copy of the outputs (logs/review_round_{k}.json, logs/pre_review_{k}/), "
            f"so the step that checks its findings may have started and been stopped, and it could not be put back "
            f"in the plan ({what}). The outputs may hold a half-applied fix: they are left as they are and no result "
            "is written from them")}


def _round_with_a_copy(state) -> Optional[int]:
    """The round due next (one more than the plan's fix steps) when `logs/` holds both a record and a copy directory
    for it, else None. Never raises."""
    try:
        k = sum(1 for s in state["plan"].sub_tasks if getattr(s, "kind", None) == "review") + 1
        logs = Path(state["work_dir"]) / "logs"
        return k if (logs / f"review_round_{k}.json").is_file() and (logs / f"pre_review_{k}").is_dir() else None
    except Exception:  # noqa: BLE001
        return None


def _at_resume(state, runtime) -> dict:
    ctx = runtime.context
    plan, outcomes = state.get("plan"), state.get("step_outcomes") or []
    if plan is None or not outcomes or state.get("review_rounds_done") is not None:
        return {}
    n = _due(state, ctx)
    last = outcomes[-1]
    if n is None or not isinstance(last, dict) or last.get("step_number") not in (None, n):
        return {}
    if any(last.get(key) for key in _SETTLED):
        return {}
    k = rounds_done(state) + 1
    rounds = int(getattr(ctx, "review_rounds", 2))
    logs = Path(state["work_dir"]) / "logs"
    path = logs / f"review_round_{k}.json"
    rec = _round_record(logs, k)
    if rec is None:
        if n >= len(plan.sub_tasks):
            return {}                   # no step of the plan to start at: the caller's restart point is not the plan's
        print(f"[independent_review] resumed at step {n + 1}: review {k} was due after step {n} and left no record "
              "(the run was stopped before it or during it); it is made now", file=sys.stderr, flush=True)
        out = dict(independent_review(state, runtime) or {})
        out.pop("review_inserted", None)        # the adaptive review of the fix step itself is not skipped
        out["resume_review_made"] = True
        return out
    if rec.get("after_step") != n:
        return {}
    findings = rec.get("findings_sent")
    if rec.get("verdict") != "findings" or rec.get("not_applied") or not isinstance(findings, list) or not findings:
        return {"review_rounds_done": rounds}
    no_copy = copy_of_round(state["work_dir"], k, n)
    if no_copy and no_copy[0] == "none":
        why = f"the run was stopped before the step that checks these findings started: {no_copy[1]}"
        _note_round(logs, k, {"not_applied": why})
        print(f"[independent_review] resumed at step {n + 1}: review {k}'s findings are recorded and not applied "
              f"({why})", file=sys.stderr, flush=True)
        return {"review_rounds_done": rounds}
    if no_copy:
        return {"resume_halt": (
            f"review {k} after step {n} had {len(findings)} finding(s) and the plan holds no step that checks them, "
            f"and {no_copy[1]}. In the first case no step that checks the findings started and the outputs are as "
            "the review read them; in the second that step may have been stopped half way, and the copy is the "
            "version to start it from. Which it is is not guessed: the outputs are left as they are and no result is "
            f"written from them. To go on without the check, remove logs/pre_review_{k}/; to run the check from "
            f"that copy, set the time of logs/pre_review_{k}/list.json to now; then resume")}
    new_plan = _with_fix_step(plan, n, findings)
    _checkpoint_plan(state, ctx, new_plan)
    print(f"[independent_review] resumed at step {n + 1}: review {k} after step {n} had {len(findings)} finding(s) "
          "and the plan held no step that checks them (the run was stopped before that step ended); the step is put "
          f"back as step {n + 1} from logs/{path.name}", file=sys.stderr, flush=True)
    return {"plan": new_plan, "review_rounds_done": k, "fix_copy_round": k}


def _findings_unapplied(state, ctx, n: int, k: int, findings: list, cleared: dict) -> dict:
    """A review made alone at the workflow deadline found something: no fix step is started. The step's answer stays
    (its last run was ok), the findings go on the reviewed step's outcome (`review_findings_unapplied`) and its round
    record, and the run ends at `deadline_stop` with a stop for resources, reason "review findings, no time to fix",
    whose estimate counts the fix step's budget."""
    from cmbagent_lg.workflow import deadline as _deadline

    fix_s = round(_deadline.fix_step_budget_s(ctx, state["plan"]))
    left = _deadline.remaining(ctx)
    entry = {"round": k, "after_step": n, "findings": list(findings), "fix_estimate_s": fix_s,
             "seconds_left": round(max(left, 0.0))}
    _note_round(Path(state["work_dir"]) / "logs", k, {"not_applied": "review findings, no time to fix",
                                                      "fix_estimate_s": fix_s})
    outcomes = [dict(o) if isinstance(o, dict) else o for o in (state.get("step_outcomes") or [])]
    out: dict = {**cleared, "review_rounds_done": int(getattr(ctx, "review_rounds", 2)),
                 "deadline_review_unapplied": entry}
    if outcomes and isinstance(outcomes[-1], dict):
        outcomes[-1]["review_findings_unapplied"] = list(outcomes[-1].get("review_findings_unapplied") or []) + [entry]
        out["step_outcomes"] = outcomes
    print(f"[independent_review] round {k} after step {n}: {len(findings)} finding(s) and no time to fix them before "
          f"the workflow deadline (a fix step needs about {fix_s} s); the run stops", file=sys.stderr, flush=True)
    return out


def _deadline_skip(state, ctx, n: int, k: int) -> Optional[dict]:
    """With a workflow deadline, round K is made only when the time left covers the review call, a minimal fix step
    and a run of the reviewed step's script (`deadline.review_fits`); otherwise its record says "review skipped:
    workflow deadline", no further round is made, and the state update saying so is returned; None when it fits."""
    from cmbagent_lg.workflow import deadline as _deadline

    step = state["plan"].sub_tasks[n - 1] if 1 <= n <= len(state["plan"].sub_tasks) else None
    ok, why = _deadline.review_fits(ctx, state.get("work_dir"), n, step)
    if ok:
        return None
    left, need = _deadline.review_need(ctx, state.get("work_dir"), n, step)
    skipped = {"round": k, "after_step": n, "reason": "workflow deadline", "seconds_left": round(max(left, 0.0)),
               "seconds_needed": round(need)}
    logs = Path(state["work_dir"]) / "logs"
    try:
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"review_round_{k}.json").write_text(json.dumps(
            {"round": k, "after_step": n, "verdict": "skipped", "skipped": "review skipped: workflow deadline",
             "why": why}, indent=1))
    except OSError:
        pass
    print(f"[independent_review] round {k} after step {n}: review skipped: workflow deadline ({why})",
          file=sys.stderr, flush=True)
    events = list(state.get("deadline_events") or []) + [{"what": "review round", "round": k, "after_step": n,
                                                          "why": why}]
    out: dict = {"review_rounds_done": int(getattr(ctx, "review_rounds", 2)), "deadline_events": events}
    # The reviewed step's outcome carries the skip, so the run records list it (`review_skipped`), whatever the
    # run's end.
    outcomes = [dict(o) if isinstance(o, dict) else o for o in (state.get("step_outcomes") or [])]
    if outcomes and isinstance(outcomes[-1], dict):
        outcomes[-1]["review_skipped"] = list(outcomes[-1].get("review_skipped") or []) + [skipped]
        out["step_outcomes"] = outcomes
        try:
            from cmbagent_lg.deep_research.nodes import _checkpoint

            _checkpoint(state.get("work_dir"), state["plan"], outcomes, list(state.get("step_summaries") or []),
                        ctx=ctx)
        except Exception:  # noqa: BLE001 - a record, never a cause of failure
            pass
    return out


def _note_round(logs: Path, k: int, extra: dict) -> None:
    try:
        p = logs / f"review_round_{k}.json"
        rec = json.loads(p.read_text())
        rec.update(extra)
        p.write_text(json.dumps(rec, indent=1, default=str))
    except (OSError, ValueError):
        pass


def restore_before_fix(work_dir, k: int) -> dict:
    """After fix step `k` failed: make the outputs equal to the copy the rule chooses (`fix_guard.choose_version`) and
    write the choice to the round's record. The choice with `restore`, the result of `restore_outputs`."""
    from cmbagent_lg.workflow.fix_guard import choose_version

    choice = choose_version(work_dir, k)
    res = restore_outputs(work_dir, choice["version"])
    _note_round(Path(work_dir) / "logs", k, {"after_failed_fix": {**choice, "restore": res}})
    if "error" not in res:
        print(f"[independent_review] fix step {k} failed; outputs put back to {choice['version']}: {choice['why']}",
              file=sys.stderr, flush=True)
    return {**choice, "restore": res}


def _void_step(wd: Path, n: int, note: str) -> None:
    """Empty step `n`'s manifest, so a caller's harvest takes nothing from it."""
    manifest = wd / "logs" / f"step_{n}_data_manifest.json"
    try:
        rec = json.loads(manifest.read_text()) if manifest.is_file() else {}
        rec.update(files=[], review_step_failed=True, note=note)
        manifest.write_text(json.dumps(rec, indent=2))
    except (OSError, ValueError):
        pass


def void_undone_fixes(state, outcomes: list, summaries: list, n: int, k: int, choice: dict) -> None:
    """When the version put back after fix step `k` (plan step `n`) is older than the one before it, the fix steps in
    between are undone as well: their manifests are emptied, their summaries replaced, and their outcomes get
    `review_fix_undone`. `outcomes` and `summaries` are changed in place; nothing when no step was undone."""
    fixes = [i for i, s in enumerate(state["plan"].sub_tasks[:n - 1], 1) if getattr(s, "kind", None) == "review"]
    for i in fixes[len(fixes) - (k - choice["round"]):]:
        note = (f"the changes of this step were undone after the check of review {k}'s findings failed: the outputs "
                f"were put back to {choice['version']} ({choice['why']})")
        _void_step(Path(state["work_dir"]), i, note)
        for j, o in enumerate(outcomes):
            if isinstance(o, dict) and o.get("step_number") == i:
                outcomes[j] = {**o, "review_fix_undone": {"by_step": n, "version": choice["version"],
                                                          "why": choice["why"]}}
        if i <= len(summaries):
            summaries[i - 1] = f"### Step {i} (engineer): review check\n\n({note}; nothing of it is a result)"


def _after_failed_review_step(state, ctx):
    """The step that checked a review's findings failed: put the outputs back to an earlier version
    (`restore_before_fix`), empty its manifest and replace its summary (so nothing of the failed attempt is harvested
    or read as a result), record the failure and the version put back on its outcome, count it as done (the run's own
    plan had completed), and stop reviewing. A step whose outputs could not be restored keeps its failed outcome."""
    from cmbagent_lg.deep_research.nodes import _checkpoint

    k = rounds_done(state)
    n = state.get("step_index", 1) - 1
    wd = Path(state["work_dir"])
    choice = restore_before_fix(wd, k)
    res = choice["restore"]
    outcomes = list(state.get("step_outcomes") or [])
    last = dict(outcomes[-1])
    rounds = int(getattr(ctx, "review_rounds", 2))
    if "error" in res:
        last.update(review_step_failed=True, review_restore_error=res["error"])
        outcomes[-1] = last
        print(f"[independent_review] the review step failed and its outputs could not be restored ({res['error']});"
              " the step stays failed", file=sys.stderr, flush=True)
        return {"step_outcomes": outcomes, "review_rounds_done": rounds}
    older = choice["round"] < k
    note = (f"the check of review {k}'s findings failed ({last.get('reason')}); the outputs were made equal to those "
            f"from before {'review ' + str(choice['round']) + chr(39) + 's fix step' if older else 'it'} "
            f"({res['restored']} file(s) put back, {len(res['removed'])} created {'since' if older else 'by it'} "
            f"removed)" + (f", because {choice['why']}" if older else "")
            + f"; the findings of review {choice['round']} on them stay open")
    last.update(fulfilled=True, review_step_failed=True, review_reason=last.get("reason"), reason=note,
                review_restore={**res, **{key: choice[key] for key in ("version", "round", "why", "passed_over")}})
    outcomes[-1] = last
    _void_step(wd, n, note)
    summaries = list(state.get("step_summaries") or [])
    if summaries:
        summaries[-1] = f"### Step {n} (engineer): review check\n\n({note}; nothing of it is a result)"
    if older:
        void_undone_fixes(state, outcomes, summaries, n, k, choice)
    print(f"[independent_review] {note}; the run continues", file=sys.stderr, flush=True)
    try:
        _checkpoint(state.get("work_dir"), state["plan"], outcomes, summaries, ctx=ctx)
    except Exception:  # noqa: BLE001
        pass
    return {"step_outcomes": outcomes, "step_summaries": summaries, "review_rounds_done": rounds}


def independent_review(state, runtime):
    """Review the work after the last engineer step; with findings, insert the step that checks them. After that
    step fails, restore an earlier version of the outputs and let the run go on (`_after_failed_review_step`). Never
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
    if outcomes and isinstance(outcomes[-1], dict) and outcomes[-1].get("deadline_cut"):
        return {}                         # the workflow deadline cut the step: its outputs were already settled
    if (plan is not None and outcomes and not outcomes[-1].get("fulfilled") and state.get("work_dir")
            and 1 <= n_last <= len(plan.sub_tasks) and getattr(plan.sub_tasks[n_last - 1], "kind", None) == "review"):
        if outcomes[-1].get("review_copy_missing"):
            # The fix step did not start because its copy is not its round's (`before_fix_step`): it changed nothing,
            # and putting a copy back would be putting back the one that was refused. The step stays failed.
            return {"review_rounds_done": int(getattr(ctx, "review_rounds", 2))}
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
            _checkpoint(state.get("work_dir"), state["plan"], outcomes, list(state.get("step_summaries") or []), ctx=ctx)
        except Exception:  # noqa: BLE001
            pass
    return out


def _clear_unavailable(state, ctx=None) -> tuple:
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
        _checkpoint(state.get("work_dir"), state["plan"], outcomes, list(state.get("step_summaries") or []), ctx=ctx)
    except Exception:  # noqa: BLE001
        pass
    return {"step_outcomes": outcomes, "review_unavailable": False}, cleared


_PARTIAL_KEYS = ("review_partial", "review_partial_code", "review_omitted_code", "review_task_cut",
                 "review_not_seen", "review_finding_candidates", "review_partial_note")


def _partial(answered: list) -> dict:
    """How much the reviews that answered saw, for the round's record:
    - `partial_code`: none of them was shown all of the code; then `omitted_code`, `code_not_read` and
      `whole_code` of the first;
    - `task_cut`: none of them was shown all of the task; then `task_omitted_chars` and `task_chars` of the first;
    - `not_seen`: what any of them named, and `finding_candidates`: the texts among these that read like a
      finding;
    - `review_partial`: none of them was a full review (each had code or task left out of its prompt, or named a
      part), or one of them named a part it was not shown: a second review that named none has not seen that part
      either;
    - `review_partial_note`: the reasons in words, "" for a full review."""
    def full(r):
        return not (r.get("partial_code") or r.get("task_cut") or r.get("not_seen"))

    partial_code = bool(answered) and all(r.get("partial_code") for r in answered)
    task_cut = bool(answered) and all(r.get("task_cut") for r in answered)
    not_seen: list = []
    candidates: list = []
    for r in answered:
        not_seen += [x for x in r.get("not_seen") or [] if x not in not_seen]
        candidates += [x for x in r.get("finding_candidates") or [] if x not in candidates]
    partial = bool(answered) and (not any(full(r) for r in answered) or bool(not_seen))
    out = {"review_partial": partial, "partial_code": partial_code,
           "omitted_code": (answered[0].get("omitted_code") or []) if partial_code else [],
           "task_cut": task_cut, "not_seen": not_seen, "finding_candidates": candidates}
    why = []
    if partial_code:
        lines = _some([str(o.get("path")) + (" lines " + ", ".join(f"{a}-{z}" for a, z in o.get("lines") or []))
                       for o in out["omitted_code"]], 8, 900)
        unread = answered[0].get("code_not_read")
        if isinstance(unread, dict):
            out["code_not_read"] = unread
            lines += ("; " if lines else "") + _not_read(unread)
        why.append(f"lines of the code were not shown to the reviewer ({lines})")
        if isinstance(answered[0].get("whole_code"), dict):
            out["whole_code"] = answered[0]["whole_code"]
            why.append(str(out["whole_code"].get("note") or ""))
    if task_cut:
        out.update(task_omitted_chars=answered[0].get("task_omitted_chars"), task_chars=answered[0].get("task_chars"))
        why.append(f"{out['task_omitted_chars']} of the {out['task_chars']} characters of the task text were not "
                   "shown to the reviewer")
    if partial and not_seen:
        why.append(f"the reviewer named {len(not_seen)} part(s) it needed and was not shown")
    if partial and candidates:
        why.append(f"{len(candidates)} of these texts read like a finding, which no step has checked")
    out["review_partial_note"] = _redact("; ".join(x for x in why if x)) if partial else ""
    return out


def _record_partial(state, cleared: dict, partial: dict, ctx=None) -> dict:
    """The state update after a verdict "ok", for how much the review saw. After a partial review the outcome of
    the reviewed step gets `review_partial`, `review_partial_code`, `review_omitted_code`, `review_task_cut`,
    `review_not_seen`, `review_finding_candidates` (when there are any) and `review_partial_note`, the state
    carries `review_partial`, and the run and status records are written again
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
                            review_omitted_code=partial["omitted_code"], review_task_cut=partial["task_cut"],
                            review_not_seen=partial["not_seen"], review_partial_note=partial["review_partial_note"])
        if partial["finding_candidates"]:
            outcomes[-1]["review_finding_candidates"] = partial["finding_candidates"]
    try:
        _checkpoint(state.get("work_dir"), state["plan"], outcomes, list(state.get("step_summaries") or []), ctx=ctx)
    except Exception:  # noqa: BLE001
        pass
    return {"step_outcomes": outcomes, "review_partial": bool(partial.get("review_partial"))}


def fix_step(findings: list):
    """The engineer step that checks a review's findings, fixes what it confirms and refutes the rest."""
    from cmbagent_lg.planning.schemas import Step

    return Step(sub_task=WORKFLOW_YAML["review_step"].strip(), sub_task_agent="engineer", kind="review",
                bullet_points=list(WORKFLOW_YAML["review_bullets"]) + format_findings(findings))


def _with_fix_step(plan, n: int, findings: list):
    """`plan` with the fix step for `findings` right after its step `n` (the reviewed one)."""
    tasks = list(plan.sub_tasks)
    tasks.insert(n, fix_step(findings))
    return plan.model_copy(update={"sub_tasks": tasks})


def _checkpoint_plan(state, ctx, plan, outcomes=None) -> None:
    """Write the run record for `plan` with the outcomes and summaries the state holds. Never raises."""
    try:
        from cmbagent_lg.deep_research.nodes import _checkpoint

        _checkpoint(state.get("work_dir"), plan, list(outcomes or state.get("step_outcomes") or []),
                    list(state.get("step_summaries") or []), ctx=ctx)
    except Exception:  # noqa: BLE001 - a record, never a cause of failure
        pass


def _review_round(state, ctx):
    n = _due(state, ctx)
    if n is None:
        return {}
    k = rounds_done(state) + 1
    review_only = False
    if getattr(ctx, "workflow_deadline", None) is not None:
        # The workflow deadline (`deadline.review_mode`): a full round, the review alone (no time for a fix step),
        # or no round.
        from cmbagent_lg.workflow import deadline as _deadline

        step_n = state["plan"].sub_tasks[n - 1] if 1 <= n <= len(state["plan"].sub_tasks) else None
        mode, _, _, fitting = _deadline.review_mode(ctx, state.get("work_dir"), n, step_n)
        if mode == "skip":
            return _deadline_skip(state, ctx, n, k)
        review_only = mode == "review_only"
        if review_only:
            print(f"[independent_review] round {k} after step {n}: the review alone (no time for a fix step before "
                  "the workflow deadline)", file=sys.stderr, flush=True)
    samples = max(1, int(getattr(ctx, "review_samples", 1)))
    sample_note: dict = {}
    if getattr(ctx, "workflow_deadline", None) is not None and fitting < samples:
        # The samples are made one after another: only as many as fit before the deadline are made.
        sample_note = {"samples_configured": samples, "samples_made": fitting,
                       "samples_cut": "workflow deadline"}
        print(f"[independent_review] round {k} after step {n}: {fitting} of {samples} review sample(s), as many as "
              "fit before the workflow deadline", file=sys.stderr, flush=True)
        samples = fitting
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
    cleared, earlier = _clear_unavailable(state, ctx) if verdict != NO_VERDICT else ({}, [])
    partial = _partial(answered)
    try:
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"review_round_{k}.json").write_text(json.dumps(
            {"round": k, "after_step": n, "verdict": verdict, "verdict_models": models,
             # The models the reviews were configured with, and each switch to a fallback (`review_once`).
             "configured_models": sorted({str(r.get("model")) for r in records if r.get("model")}),
             **({"failovers": [r["failover"] for r in records if r.get("failover")]}
                if any(r.get("failover") for r in records) else {}),
             "reviews_failed": len(records) - len(answered), "review_unavailable": verdict == NO_VERDICT,
             **partial,
             "reviews": records, "findings_sent": findings, "delivered": delivered,
             "follows_fix": previous is not None, **({"earlier_no_verdict": earlier} if earlier else {}),
             **sample_note},
            indent=1, default=str))
    except OSError:
        pass
    print(f"[independent_review] round {k} after step {n}: {verdict}, {len(findings)} finding(s) from "
          f"{len(answered)} of {samples} review(s)" + (f", answered by {', '.join(models)}" if models else "")
          + (f"; PARTIAL REVIEW: {partial['review_partial_note']}" if partial["review_partial"] else "")
          + "".join(f"\n  - {f.get('title')}" for f in findings), file=sys.stderr, flush=True)
    if verdict == NO_VERDICT:
        errors = "; ".join(str(r.get("error")) for r in records if r.get("error"))
        return _unavailable(state, ctx, f"no review of round {k} gave a verdict" + (f" ({errors})" if errors else ""))
    if not findings:
        # Nothing to check: no further review either (the work has not changed since). An ok of a review that did
        # not see everything is recorded as that.
        return {**cleared, "review_rounds_done": int(getattr(ctx, "review_rounds", 2)),
                **_record_partial(state, cleared, partial, ctx)}
    if review_only:
        return _findings_unapplied(state, ctx, n, k, findings, cleared)
    backup = _backup_outputs(state["work_dir"], k)
    if "skipped" in backup:
        # Without a backup a failed fix could not be undone: the findings are recorded, not applied.
        print(f"[independent_review] findings recorded but not applied: {backup['skipped']}", file=sys.stderr,
              flush=True)
        _note_round(logs, k, {"not_applied": backup["skipped"]})
        return {**cleared, "review_rounds_done": int(getattr(ctx, "review_rounds", 2))}
    # The copy is whole and was taken for this round: said in the round's record (`copy_of_round`).
    _note_round(logs, k, {"outputs_copy": {"name": f"pre_review_{k}", "files": backup.get("files")}})
    new_plan = _with_fix_step(state["plan"], n, findings)
    # The run record holds the plan with the fix step from here on, as it does after every other change of the plan:
    # a run stopped inside the fix step is then resumed at that step, not at the step after it.
    _checkpoint_plan(state, ctx, new_plan, cleared.get("step_outcomes"))
    return {**cleared, "plan": new_plan, "review_rounds_done": k, "review_inserted": True, "fix_copy_round": k}
