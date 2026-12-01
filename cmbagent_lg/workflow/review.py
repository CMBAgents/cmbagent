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
    b = {"task": task, "code": [], "outputs": [], "reports": [], "delivered": [], "other": [], "work_dir": wd}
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
            elif top in _ENGINE_DIRS:
                continue
            elif not rel_root.parts and f.endswith((".json", ".md", ".txt", ".csv")) and size <= 60_000:
                b["delivered"].append({"path": rel, "text": _read(p, 60_000)})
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


def delivered_files(work_dir) -> dict:
    """{path: text} of the delivered files a review reads (the small top-level files of the run directory)."""
    return {d["path"]: d["text"] for d in collect_delivered(Path(work_dir))}


def collect_delivered(wd: Path) -> list:
    out = []
    for p in sorted(wd.iterdir()) if wd.is_dir() else []:
        if p.is_file() and not p.is_symlink() and p.suffix in (".json", ".md", ".txt", ".csv") \
                and p.stat().st_size <= 60_000:
            out.append({"path": p.name, "text": _read(p, 60_000)})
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

    from cmbagent_lg.llms import chat_model, invoke_with_transient_retry, model_failure_types
    from cmbagent_lg.self_debug.loop_engineer import context_window

    model_name = model_name or getattr(ctx, "review_model", None) or ctx.engineer_model
    budget = BUDGET["large"] if context_window(ctx, model_name) >= 150_000 else BUDGET["small"]
    prompt = render(collect(work_dir, ctx), budget, previous=previous)
    rec = {"model": model_name, "prompt_chars": len(prompt)}
    t0 = time.time()
    parsed, text = None, ""
    for attempt in (1, 2):
        try:
            msg = invoke_with_transient_retry(
                lambda: chat_model(model_name, "critic").invoke([HumanMessage(prompt)],
                                                                config={"tags": ["independent_review"]}),
                label=f"independent review attempt {attempt}")
        except model_failure_types() as e:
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
    if not getattr(ctx, "final_review", True) or not state.get("work_dir"):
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
    if state.get("review_rounds_done", 0) >= int(getattr(ctx, "review_rounds", 2)):
        return None
    return n


def independent_review(state, runtime):
    """Review the work after the last engineer step; with findings, insert the step that checks them."""
    from cmbagent_lg.planning.schemas import Step

    ctx = runtime.context
    n = _due(state, ctx)
    if n is None:
        return {}
    k = state.get("review_rounds_done", 0) + 1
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
    plan = state["plan"]
    step = Step(sub_task=WORKFLOW_YAML["review_step"].strip(), sub_task_agent="engineer", kind="review",
                bullet_points=list(WORKFLOW_YAML["review_bullets"]) + format_findings(findings))
    tasks = list(plan.sub_tasks)
    tasks.insert(n, step)
    return {"plan": plan.model_copy(update={"sub_tasks": tasks}), "review_rounds_done": k, "review_inserted": True}
