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
never "no finding". The verdict "ok" is read from a reply only when its ok block holds the two keys of the form and
nothing else, its braces are the only ones of the reply, and it ends the reply (`read_reply` has the whole rule,
which does not depend on how a finding might be written). One review makes up to three attempts, each
bounded by `PlanContext.review_call_timeout_s`: the review model; the same model once more with thinking off (the
registry's `no_thinking` fields) and an instruction to reply with the findings block alone; then the fallback model
(`review_fallback_model`, else the engineer's when it is another model). Inside an attempt, a request that met a
rate limit, a connection error, a timeout or a 5xx is sent again at most `RESENDS_MAX` times. A round in which no
review gave a verdict is recorded as "no_verdict": the run continues, and the reviewed step's outcome and the graph
state carry `review_unavailable`.

Ported from the benchmark's opencode+review harness (its review_phase.py), where a reviewer
of the agent's own model found the dominant cause in 4 of 6 wrong answers and raised no finding on 14 correct ones.
Every review is written to `logs/review_round_K.json`, with each of its attempts.
"""

from __future__ import annotations

import contextvars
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
BUDGET = {"small": 100_000, "large": 240_000}     # prompt characters (about 3 characters a token for code and logs)
_ENGINE_DIRS = {"codebase", "logs", "planning", "chats", "__pycache__", ".git"}
_TEXT_OUT = (".log", ".txt", ".out", ".csv", ".md", ".json")
_SKIP_CODE = re.compile(r"_(failure|bounced)_\d+\.py$")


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


def transcript(work_dir: Path, max_in: int, max_out: int) -> list:
    """What was run and printed: the loop transcripts (model texts, tool calls and outputs, clipped), else the logs of
    the steps' final runs."""
    logs = work_dir / "logs"
    items: list = []
    loops = _latest_loops(logs) if logs.is_dir() else []
    for p in loops:
        items.append(("text", f"=== {p.name} ==="))
        for line in _read(p).splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("kind") == "model" and (r.get("text") or "").strip():
                items.append(("text", "ENGINEER: " + _clip(r["text"].strip(), 3000)))
            elif r.get("kind") == "tool":
                a = r.get("args") or {}
                ran = a.get("command") or a.get("content") or json.dumps(a)
                items.append(("tool", f"TOOL {r.get('tool')} {a.get('path', '')}\n--- ran ---\n{_clip(str(ran), max_in)}"
                                      f"\n--- printed ---\n{_clip(str(r.get('output', '')), max_out)}"))
    codebase = work_dir / "codebase"
    for p in sorted(codebase.glob("step_*.log")) if codebase.is_dir() else []:
        if not _SKIP_CODE.search(p.name.replace(".log", ".py")):
            items.append(("tool", f"=== {p.name} (the final run of the step's script) ===\n{_clip(_read(p), max_out * 2)}"))
    return items


def collect(work_dir, ctx) -> dict:
    """Everything the reviewer may read, from the run directory and the run context."""
    wd = Path(work_dir)
    task = ctx.main_task
    extra = (getattr(ctx, "planner_append_instructions", "") or "").strip()
    if extra:
        task += "\n\n----- INSTRUCTIONS GIVEN WITH THE TASK -----\n" + extra
    delivered = delivered_files(wd)
    b = {"task": task, "code": [], "outputs": [], "reports": [], "other": [], "work_dir": wd,
         "delivered": [{"path": k, "text": v} for k, v in delivered.items()]}
    seen = set()
    for root, dirs, files in os.walk(wd):
        rel_root = Path(root).relative_to(wd)
        top = rel_root.parts[0] if rel_root.parts else ""
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__" and not d.endswith("_scratch")
                         and not d.endswith("_loop_outputs") and len(rel_root.parts) < 3)
        for f in sorted(files):
            p = Path(root) / f
            rel = str(p.relative_to(wd))
            if not p.is_file() or p.is_symlink():
                continue
            size = p.stat().st_size
            if f.endswith(".py"):
                if top in ("logs", "planning") or _SKIP_CODE.search(f):
                    continue
                text = _read(p, 400_000)
                h = hashlib.sha256(text.encode()).hexdigest()
                if h in seen:
                    continue
                seen.add(h)
                b["code"].append({"path": rel, "text": text, "mtime": p.stat().st_mtime})
            elif top == "reports" or (top == "logs" and f.endswith("_report.md")):
                b["reports"].append({"path": rel, "text": _read(p, 60_000), "mtime": p.stat().st_mtime})
            elif top in _ENGINE_DIRS or rel in delivered:
                continue
            elif f.endswith(_TEXT_OUT) and size <= 20_000:
                b["outputs"].append({"path": rel, "text": _read(p, 20_000), "mtime": p.stat().st_mtime})
            else:
                b["other"].append(f"{rel} ({size} bytes)")
    b["code"].sort(key=lambda c: -c["mtime"])
    b["outputs"].sort(key=lambda o: -o["mtime"])
    b["reports"].sort(key=lambda r: -r["mtime"])
    return b


def render_followup(previous: Optional[dict]) -> str:
    """The section of a review that follows a fix: the previous round's findings and the delivered files as they were
    before the fix (`previous`: {"findings": [...], "delivered": {path: text}}). "" for a first review."""
    if not previous or not previous.get("findings"):
        return ""
    before = "\n\n".join(f"=== {p} ===\n{_clip(t, 8000)}" for p, t in (previous.get("delivered") or {}).items())
    return WORKFLOW_YAML["review_followup"].format(findings="\n".join(format_findings(previous["findings"])),
                                                   before=before or "(no delivered file was recorded)")


_DELIVERED_EXT = (".json", ".md", ".txt", ".csv")
_DELIVERED_MAX_FILES = 40


def delivered_files(work_dir) -> dict:
    """{relative path: text} of the delivered files a review reads: the small text files at the top of the run
    directory and in `data/` (where callers such as a paper pipeline put every output), at most
    `_DELIVERED_MAX_FILES`, newest first within `data/`."""
    wd = Path(work_dir)
    out: dict = {}
    for base, limit in ((wd, 60_000), (wd / "data", 20_000)):
        if not base.is_dir():
            continue
        files = [p for p in base.iterdir() if p.is_file() and not p.is_symlink() and p.suffix in _DELIVERED_EXT
                 and p.stat().st_size <= limit]
        files.sort(key=lambda p: (base != wd, -p.stat().st_mtime))
        for p in files:
            if len(out) >= _DELIVERED_MAX_FILES:
                break
            out[str(p.relative_to(wd))] = _read(p, limit)
    return out


def render(b: dict, budget: int = BUDGET["small"], max_findings: int = MAX_FINDINGS,
           previous: Optional[dict] = None) -> str:
    """The reviewer's prompt within `budget` characters: task, delivered files and accounts first, then the code
    (newest first), then the transcript and small outputs shrunk until everything fits."""
    head = WORKFLOW_YAML["review"].format(max=max_findings)
    task = _clip(b["task"], int(budget * 0.35))
    delivered = "\n\n".join(f"=== {d['path']} ===\n{_clip(d['text'], 8000)}" for d in b["delivered"]) or "(none)"
    reports = "\n\n".join(f"=== {r['path']} ===\n{_clip(r['text'], 6000)}" for r in b["reports"][:8]) or "(none)"
    fixed = len(head) + len(task) + len(delivered) + len(reports) + 2000
    left = max(budget - fixed, 20_000)
    code_budget, rest = int(left * 0.5), left - int(left * 0.5)
    parts, shown, omitted = [], 0, []
    for c in b["code"]:
        text = number_lines(c["text"])
        if shown + len(text) > code_budget:
            if shown < code_budget * 0.9 and len(text) > 4000:
                text = _clip(text, code_budget - shown)
            else:
                omitted.append(f"{c['path']} ({len(c['text'])} characters)")
                continue
        parts.append(f"=== {c['path']} ===\n{text}")
        shown += len(text)
    code = "\n\n".join(parts) or "(no code)"
    if omitted:
        code += "\n\n[scripts not shown for space: " + "; ".join(omitted) + "]"
    rest += code_budget - shown
    tr, outs = "", ""
    for max_in, max_out in ((1500, 3000), (1000, 2000), (600, 1200), (300, 600)):
        items = transcript(b["work_dir"], max_in, max_out)
        tr = "\n\n".join(x for _, x in items)
        outs = "\n\n".join(f"=== {o['path']} ===\n{_clip(o['text'], max_out)}" for o in b["outputs"])
        if len(tr) + len(outs) <= rest:
            break
    if len(tr) + len(outs) > rest:                     # keep the newest part of the transcript
        outs = _clip(outs, rest // 4)
        tr = tr[-(rest - len(outs)):]
    other = "; ".join(b["other"][:60]) or "none"
    followup = render_followup(previous)
    return (f"{head}\n\n##### TASK #####\n{task}\n\n##### CODE (line numbers added) #####\n{code}\n\n"
            f"##### TRANSCRIPT: what was run and what was printed #####\n{tr or '(none)'}\n\n"
            f"##### SMALL OUTPUT FILES #####\n{outs or 'none'}\n\n##### OTHER FILES (not shown) #####\n{other}\n\n"
            f"##### ENGINEERS' ACCOUNTS AND REPORTS #####\n{reports}\n\n##### DELIVERED FILES #####\n{delivered}\n"
            + (f"\n{followup}\n" if followup else ""))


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


def _read_block(pairs: list) -> tuple:
    """(verdict, findings, malformed, why) of one JSON object that names `verdict` or `findings`, from the pairs
    of its outermost level. Keys are compared without regard to case.

    - Its findings are the entries of every `findings` list it holds: with the key repeated, of all of them.
    - An entry is a usable finding when it is an object with a title and evidence. An entry whose whole `action`
      asks for nothing (`NO_ACTION`) is a check that passed and is left out. Any other entry is malformed.
    - With a usable finding the verdict is "findings", whatever the block calls itself; the malformed entries are
      counted and at most `MAX_FINDINGS` findings are kept.
    - The verdict is "ok" only for the two keys `verdict` and `findings`, each once and no other key beside them,
      with the stated verdict "ok" and an empty list. Any other key could carry what the list should hold (a
      second list, a note, a count), and none is asked for.
    - Anything else is a block that cannot be used: verdict None, and `why` says what is wrong with it. So is a
      block that states two different verdicts."""
    keys = [_key(k) for k, _ in pairs]
    verdicts = {str(v or "").strip().lower() for k, v in pairs if _key(k) == "verdict"}
    if len(verdicts) > 1:
        return None, [], 0, "its findings block states `verdict` more than once, with different values"
    stated = "".join(verdicts)
    lists = [v for k, v in pairs if _key(k) == "findings" and isinstance(v, list)]
    if not lists:
        return None, [], 0, "its findings block holds no `findings` list"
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
        return "findings", usable[:MAX_FINDINGS], malformed, ""
    if malformed:
        return None, [], malformed, (f"none of the {len(raw)} entries of its findings list is an object with a "
                                     "`title` and `evidence`")
    if stated == "ok" and raw:
        return None, [], 0, "its verdict is ok but its findings list is not empty"
    if stated == "ok" and len(keys) != len(set(keys)):
        return None, [], 0, "its ok block holds a key more than once"
    if stated == "ok" and set(keys) != {"verdict", "findings"}:
        return None, [], 0, "its ok block holds a key besides `verdict` and `findings`"
    if stated == "ok":
        return "ok", [], 0, ""
    if stated == "findings":
        return None, [], 0, "its verdict is findings but its list holds no finding"
    return None, [], 0, "its findings block states no verdict"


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
    "malformed_entries": n}, or None for a reply that cannot be used, and `why` then says what is wrong with it.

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
    unusable = [why for (verdict, _, _, why), _, _ in blocks if verdict is None]
    if unusable:
        return None, unusable[-1]
    if len({verdict for (verdict, _, _, _), _, _ in blocks}) > 1:
        return None, "its findings blocks disagree: one says ok, another holds findings"
    (verdict, findings, malformed, _), start, end = blocks[-1]
    if verdict == "ok":
        if len(blocks) > 1 or _object_braces(text, start):
            return None, _OBJECT_BRACES
        if text[:start].rstrip().endswith("["):
            return None, "its ok block stands in a list"
        if not re.fullmatch(r"\s*(```)?\s*", text[end:]):
            return None, "text follows its ok block"
    return {"verdict": verdict, "findings": findings, "malformed_entries": malformed}, ""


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
    (one per attempt, see `_attempt`), `prompt_chars`, `seconds`, `reply` (of the attempt that gave the verdict,
    else the last reply that was not empty), and `error` (every failure, in order) when there is no verdict. Replies
    and exception texts are redacted. Never raises."""
    from cmbagent_lg.self_debug.loop_engineer import context_window, redact

    model_name = model_name or getattr(ctx, "review_model", None) or ctx.engineer_model
    rec: dict = {"model": model_name, "verdict": NO_VERDICT, "findings": [], "verdict_model": None, "attempts": 0,
                 "attempt_records": []}
    t0 = time.time()
    timeout_s = _call_timeout(ctx)

    def budget_of(model):
        return BUDGET["large"] if context_window(ctx, model) >= 150_000 else BUDGET["small"]

    try:
        bundle = collect(work_dir, ctx)
        prompt = redact(render(bundle, budget_of(model_name), previous=previous))
        rec["prompt_chars"] = len(prompt)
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
        try:
            fb_prompt = prompt if budget_of(fb) == budget_of(model_name) else redact(
                render(bundle, budget_of(fb), previous=previous))
        except Exception:  # noqa: BLE001 - the first prompt is still a prompt
            fb_prompt = prompt
        _, parsed = attempt("fallback", fb, fb_prompt)
    rec.update(reply=text[-20000:], seconds=round(time.time() - t0, 1))
    if parsed is not None:
        rec.update(verdict=parsed["verdict"], findings=parsed["findings"],
                   verdict_model=rec["attempt_records"][-1]["model"])
        if parsed.get("malformed_entries"):
            rec["malformed_entries"] = parsed["malformed_entries"]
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
    delivered = delivered_files(state["work_dir"])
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
    try:
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"review_round_{k}.json").write_text(json.dumps(
            {"round": k, "after_step": n, "verdict": verdict, "verdict_models": models,
             "reviews_failed": len(records) - len(answered), "review_unavailable": verdict == NO_VERDICT,
             "reviews": records, "findings_sent": findings, "delivered": delivered,
             "follows_fix": previous is not None, **({"earlier_no_verdict": earlier} if earlier else {})},
            indent=1, default=str))
    except OSError:
        pass
    print(f"[independent_review] round {k} after step {n}: {verdict}, {len(findings)} finding(s) from "
          f"{len(answered)} of {samples} review(s)"
          + "".join(f"\n  - {f.get('title')}" for f in findings), file=sys.stderr, flush=True)
    if verdict == NO_VERDICT:
        errors = "; ".join(str(r.get("error")) for r in records if r.get("error"))
        return _unavailable(state, ctx, f"no review of round {k} gave a verdict" + (f" ({errors})" if errors else ""))
    if not findings:
        # Nothing to check: no further review either (the work has not changed since).
        return {**cleared, "review_rounds_done": int(getattr(ctx, "review_rounds", 2))}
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
