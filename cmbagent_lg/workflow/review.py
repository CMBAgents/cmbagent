"""The independent review at the end of every workflow (`deep_research` node `independent_review`).

After the last engineer step of the plan has been fulfilled, a reviewer that did none of the work reads what the
engineers were given and what they left behind: the task (with the caller's instructions), the scripts with line
numbers, what was run and printed (the loop transcripts, or the step logs of the one-shot engineer), the small output
files, the delivered files and the engineers' accounts. It returns at most `MAX_FINDINGS` findings, each with its
evidence and the fix or check it asks for. With findings, one engineer step is inserted after the reviewed one, told
to check each finding, fix what it confirms and refute the rest; the step after it (a final report, say) runs as
planned. At most `PlanContext.review_rounds` reviews, each of `review_samples` independent calls whose findings are
sent together.

Ported from the benchmark's opencode+review harness (its review_phase.py), where a reviewer
of the agent's own model found the dominant cause in 4 of 6 wrong answers and raised no finding on 14 correct ones.
Every review is written to `logs/review_round_K.json`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

from cmbagent_lg.workflow.router import WORKFLOW_YAML

MAX_FINDINGS = 6
NO_ACTION = re.compile(r"\s*(no action|none\b|nothing to (do|change))", re.I)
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


def parse(text: str):
    """The findings of a reply (the last ```json block, else the outermost braces); None when there is none."""
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text or "", re.S)
    cands = blocks[::-1]
    if not cands and text and "{" in text:
        cands = [text[text.find("{"):text.rfind("}") + 1]]
    for c in cands:
        try:
            d = json.loads(c)
        except ValueError:
            continue
        if isinstance(d, dict):
            f = [x for x in (d.get("findings") or []) if isinstance(x, dict)
                 and not NO_ACTION.match(str(x.get("action") or ""))][:MAX_FINDINGS]
            return {"verdict": "findings" if f else "ok", "findings": f}
    return None


def format_findings(findings: list) -> list:
    out = []
    for i, f in enumerate(findings, 1):
        out.append(f"Finding {i}: {str(f.get('title', '')).strip()}. "
                   + " ".join(f"{k}: {str(f.get(k, '')).strip()}." for k in
                              ("class", "evidence", "affected_outputs", "action") if f.get(k)))
    return out


def review_once(work_dir, ctx, model_name: Optional[str] = None, previous: Optional[dict] = None) -> dict:
    """One review: collect, render (with the previous round's findings and delivered files when it follows a fix),
    call (one more call when the reply has no JSON), parse."""
    from langchain_core.messages import HumanMessage

    from cmbagent_lg.llms import chat_model, invoke_with_transient_retry
    from cmbagent_lg.self_debug.loop_engineer import context_window, redact

    model_name = model_name or getattr(ctx, "review_model", None) or ctx.engineer_model
    rec = {"model": model_name}
    t0 = time.time()
    parsed, text = None, ""
    try:
        budget = BUDGET["large"] if context_window(ctx, model_name) >= 150_000 else BUDGET["small"]
        prompt = redact(render(collect(work_dir, ctx), budget, previous=previous))
        rec["prompt_chars"] = len(prompt)
    except Exception as e:  # noqa: BLE001 - a review that cannot be prepared is skipped, never fatal
        rec.update(error=f"{type(e).__name__}: {str(e)[:300]}", findings=[], verdict=None)
        return rec
    for attempt in (1, 2):
        try:
            msg = invoke_with_transient_retry(
                lambda: chat_model(model_name, "critic").invoke([HumanMessage(prompt)],
                                                                config={"tags": ["independent_review"]}),
                label=f"independent review attempt {attempt}")
        except Exception as e:  # noqa: BLE001 - any model error (context too long, rate limit, ...): no review
            rec.update(error=f"{type(e).__name__}: {str(e)[:300]}", findings=[], verdict=None)
            return rec
        text = msg.text or ""
        parsed = parse(text)
        rec["attempts"] = attempt
        if parsed is not None:
            break
    rec.update(reply=text[-20000:], seconds=round(time.time() - t0, 1),
               verdict=parsed["verdict"] if parsed else None, findings=parsed["findings"] if parsed else [])
    if parsed is None:
        rec["error"] = "no JSON findings in the reply"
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
    except Exception as e:  # noqa: BLE001 - a review that fails is skipped; the run's own outcome stands
        print(f"[independent_review] skipped after an error: {type(e).__name__}: {str(e)[:300]}",
              file=sys.stderr, flush=True)
        return {"review_rounds_done": int(getattr(ctx, "review_rounds", 2))}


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
    try:
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"review_round_{k}.json").write_text(json.dumps(
            {"round": k, "after_step": n, "reviews": records, "findings_sent": findings, "delivered": delivered,
             "follows_fix": previous is not None}, indent=1, default=str))
    except OSError:
        pass
    print(f"[independent_review] round {k} after step {n}: {len(findings)} finding(s) from {samples} review(s)"
          + "".join(f"\n  - {f.get('title')}" for f in findings), file=sys.stderr, flush=True)
    if not findings:
        # Nothing to check: no further review either (the work has not changed since).
        return {"review_rounds_done": int(getattr(ctx, "review_rounds", 2))}
    backup = _backup_outputs(state["work_dir"], k)
    if "skipped" in backup:
        # Without a backup a failed fix could not be undone: the findings are recorded, not applied.
        print(f"[independent_review] findings recorded but not applied: {backup['skipped']}", file=sys.stderr,
              flush=True)
        _note_round(logs, k, {"not_applied": backup["skipped"]})
        return {"review_rounds_done": int(getattr(ctx, "review_rounds", 2))}
    plan = state["plan"]
    step = Step(sub_task=WORKFLOW_YAML["review_step"].strip(), sub_task_agent="engineer", kind="review",
                bullet_points=list(WORKFLOW_YAML["review_bullets"]) + format_findings(findings))
    tasks = list(plan.sub_tasks)
    tasks.insert(n, step)
    return {"plan": plan.model_copy(update={"sub_tasks": tasks}), "review_rounds_done": k, "review_inserted": True}
