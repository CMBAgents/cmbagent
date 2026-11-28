#!/usr/bin/env python
"""Replay stored steps through the real step evaluator node, for one checkout.

    replay_step_evaluator.py --pkg /path/to/checkout --runs RUNS --cases cases.json \
        --models model_a,model_b --arm new --n 3 --out results.jsonl
        [--variant aid_only|rule_only --old-template old/step_evaluator.yaml]
        [--workers 2] [--max-calls 400] [--sets bad,solved] [--only-facts] [--dry]

Measures what a change to the step evaluator's prompt does on steps whose outcome is
known, without running a benchmark: each case is one accepted attempt of one engineer
step of a stored run (`RUNS/<run>/planning/final_plan.json`, `codebase/step_<n>.py`,
`codebase/step_<n>.log`), judged N times by `self_debug.nodes.step_evaluator` of the
checkout named by `--pkg`, with the evaluator model named by `--models` (resolved by
`cmbagent_lg.llms` through the registry in `LLM_ENDPOINTS`; keys are never printed).
Run it once per checkout (the old one and the new one) with the same cases and compare
the two result files with `--report a.jsonl b.jsonl ...`.

`cases.json`: `[{"run": "<dir name>", "step": 2, "set": "bad" | "solved",
"reason": "<regex a right-reason feedback matches>"?, "note": "..."?}, ...]`.

What the evaluator is shown is rebuilt from the stored record:
  * the step from the plan, the script, the stdout part of the log;
  * the run's own directory prefix (`--remote-root/<run>`) is rewritten to the replay's
    working directory in the sub-task, the script and stdout, so the paths the attempt
    printed resolve;
  * the files of the attempt: the stored runs keep no outputs, so every file path the
    stdout names inside the working directory, and every output the step declares, is
    created as a placeholder (the real `answer.json` when the run has one and the step
    names it), a path an earlier step's stdout already named is created before the
    attempt's baseline, and the manifest is then built by the real
    `attempt_manifest.build`. A path outside the working directory that the stored
    stdout names (an input on the machine of the run) is marked as on disk before the
    step, which it was. The same reconstruction is used for every arm.

`--variant` isolates the two halves of a change on the new checkout: `aid_only` puts
the old `data_integrity_rules` and `negative_result_rules` back (the facts sections
stay), `rule_only` removes the two facts sections (the rules stay).

One JSON line per trial: case, arm, model, fulfilled, unmet, feedback, answer mode,
the facts computed, seconds, and `calls` (1, or 2 when the answer came from the
structured retry or the call failed). `--max-calls` stops a model before the sum would
pass it.
"""
import argparse
import collections
import concurrent.futures
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path


def _args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pkg")
    ap.add_argument("--runs")
    ap.add_argument("--cases")
    ap.add_argument("--models", default="")
    ap.add_argument("--arm", default="new")
    ap.add_argument("--variant", choices=["aid_only", "rule_only"])
    ap.add_argument("--old-template")
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--n-bad", type=int)
    ap.add_argument("--out")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--max-calls", type=int, default=400)
    ap.add_argument("--calls-used", default="", help="model=calls,... already spent elsewhere")
    ap.add_argument("--sets", default="bad,solved")
    ap.add_argument("--remote-root", default="")
    ap.add_argument("--only-facts", action="store_true", help="no model call: print the facts per case")
    ap.add_argument("--dry", action="store_true", help="no model call: print one prompt's size per case")
    ap.add_argument("--report", nargs="+", help="result files to tabulate; nothing is run")
    return ap.parse_args()


def _stdout_of(log_text: str) -> str:
    if "--- stdout ---\n" not in log_text:
        return log_text
    return log_text.split("--- stdout ---\n", 1)[1].split("\n--- stderr ---", 1)[0]


def load_case(runs: Path, case: dict, remote_root: str, work: Path) -> dict:
    run, n = case["run"], int(case["step"])
    plan = json.loads((runs / run / "planning" / "final_plan.json").read_text())["sub_tasks"]
    prefix = (remote_root.rstrip("/") + "/" + run) if remote_root else None

    def here(text: str) -> str:
        return text.replace(prefix, str(work)) if prefix else text

    spec = json.loads(here(json.dumps(plan[n - 1])))
    code = here((runs / run / "codebase" / f"step_{n}.py").read_text())
    stdout = here(_stdout_of((runs / run / "codebase" / f"step_{n}.log").read_text()))
    earlier = ""
    for k in range(1, n):
        f = runs / run / "codebase" / f"step_{k}.log"
        if f.exists():
            earlier += here(_stdout_of(f.read_text())) + "\n"
    return {"spec": spec, "code": code, "stdout": stdout, "earlier": earlier,
            "answer": runs / run / "answer.json"}


def build_sandbox(pkg, loaded: dict, step, work: Path):
    """Create the attempt's files under `work` and return the real `(manifest, info)`."""
    am = importlib.import_module("cmbagent_lg.self_debug.attempt_manifest")
    op = importlib.import_module("cmbagent_lg.self_debug.output_postcondition")
    work.mkdir(parents=True, exist_ok=True)
    (work / "data").mkdir(exist_ok=True)
    (work / "logs").mkdir(exist_ok=True)

    def inside(tok: str):
        p = Path(tok)
        p = p if p.is_absolute() else work / p
        try:
            rel = p.resolve().relative_to(work.resolve())
        except ValueError:
            return None
        return rel if rel.suffix and ".." not in rel.parts else None

    def named(text):
        out = []
        for cand in am._stdout_candidates(text):
            rel = inside(cand[0])
            if rel is not None and rel not in out:
                out.append(rel)
        return out

    def create(rel):
        f = work / rel
        if f.exists():
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        if rel.name == "answer.json" and loaded["answer"].exists():
            shutil.copyfile(loaded["answer"], f)
        else:
            f.write_bytes(b"placeholder of a stored run's output\n" * 32)

    before_paths = named(loaded["earlier"])
    for rel in before_paths:
        create(rel)
    before = am.snapshot_tree(work)
    started = am.attempt_start_ns(work / "logs")
    time.sleep(0.02)
    declared = []
    try:
        declared = [inside(p) for p in op.declared_output_paths(step)]
    except Exception:  # noqa: BLE001
        pass
    for rel in named(loaded["stdout"]) + [d for d in declared if d is not None]:
        if rel in before_paths:
            continue
        create(rel)
        os.utime(work / rel)
    after = am.snapshot_tree(work)
    manifest, info = am.build(before, after, started, loaded["stdout"], work, work)
    for c in info.get("stdout_paths") or []:
        # An input on the machine of the run: it existed there.
        if c.get("status") in ("missing", "not_found") and str(c.get("path", "")).startswith("/") \
                and not c.get("in_work_dir"):
            c["status"] = "pre_existing"
            c.setdefault("bytes", 1 << 20)
    return manifest, info


def run_trial(mods, model: str, case: dict, runs: Path, remote_root: str, base: Path, trial: int,
              only_prompt: bool = False) -> dict:
    nodes, schemas, ctx_mod, plan_mod = mods
    work = Path(tempfile.mkdtemp(prefix="wd_", dir=base))
    loaded = load_case(runs, case, remote_root, work)
    step = plan_mod.Step(**loaded["spec"])
    manifest, info = build_sandbox(None, loaded, step, work)
    state = {
        "step": step, "step_number": int(case["step"]), "attempts": 1, "work_dir": str(work),
        "execution_stdout": loaded["stdout"],
        "current_code": schemas.EngineerResponse(python_code=loaded["code"], code_explanation="replay"),
        "data_manifest": manifest, "data_manifest_info": info, "input_dir_empty": False,
    }
    ctx = ctx_mod.PlanContext(main_task="replay", evaluator_model=model)
    row = {"run": case["run"], "step": int(case["step"]), "set": case.get("set"), "model": model,
           "trial": trial}
    facts = getattr(nodes, "_evaluator_facts", None)
    if facts is not None:
        script, values = facts(state)
        row["script_facts"], row["value_facts"] = script, values
    if only_prompt:
        captured = {}

        class _Stop(Exception):
            pass

        class _Fake:
            def with_structured_output(self, _s):
                return self

            def invoke(self, msgs, config=None):
                captured["prompt"] = msgs[0].content
                raise _Stop()

        real = nodes._critic
        nodes._critic = lambda _c: _Fake()
        try:
            nodes.step_evaluator(state, types.SimpleNamespace(context=ctx))
        except _Stop:
            pass
        finally:
            nodes._critic = real
        row["prompt_chars"] = len(captured.get("prompt", ""))
        row["prompt"] = captured.get("prompt", "")
        shutil.rmtree(work, ignore_errors=True)
        return row
    t0 = time.time()
    try:
        out = nodes.step_evaluator(state, types.SimpleNamespace(context=ctx))
        v = out.get("current_step_verdict")
        mode = (out.get("step_verdict_modes") or [None])[-1]
        if v is None:
            row.update(error="evaluator_error", calls=2)
        else:
            row.update(fulfilled=bool(v.fulfilled), unmet=list(v.unmet_requirements or []),
                       feedback=v.feedback, infeasible=list(v.infeasible_requirements or []),
                       mode=mode, calls=1 if mode in (None, "first_attempt", "model") else 2)
    except Exception as e:  # noqa: BLE001
        row.update(error=f"{type(e).__name__}: {' '.join(str(e).split())[:200]}", calls=2)
    row["seconds"] = round(time.time() - t0, 1)
    shutil.rmtree(work, ignore_errors=True)
    return row


def apply_variant(variant, old_template):
    prompts = importlib.import_module("cmbagent_lg.self_debug.prompts")
    y = prompts.STEP_EVALUATOR_YAML
    if variant == "aid_only":
        import yaml
        old = yaml.safe_load(Path(old_template).read_text())
        for key in ("data_integrity_rules", "negative_result_rules"):
            y[key] = old[key]
    elif variant == "rule_only":
        y["script_facts_block"] = ""
        y["output_values_block"] = ""


def report(files):
    rows = []
    for f in files:
        arm = Path(f).stem
        for line in Path(f).read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                r.setdefault("arm", arm)
                rows.append(r)
    table = collections.defaultdict(lambda: collections.Counter())
    for r in rows:
        key = (r["model"], r["arm"], r["set"])
        t = table[key]
        t["trials"] += 1
        t["calls"] += r.get("calls", 1)
        if "error" in r:
            t["errors"] += 1
        elif r["fulfilled"]:
            t["fulfilled"] += 1
        else:
            t["rejected"] += 1
            if r.get("right_reason"):
                t["right_reason"] += 1
    print(f"{'model':24s} {'arm':10s} {'set':7s} trials rejected right_reason fulfilled errors calls")
    for key in sorted(table):
        t = table[key]
        print(f"{key[0]:24s} {key[1]:10s} {key[2]:7s} {t['trials']:6d} {t['rejected']:8d} "
              f"{t['right_reason']:12d} {t['fulfilled']:9d} {t['errors']:6d} {t['calls']:5d}")


def main():
    a = _args()
    if a.report:
        return report(a.report)
    sys.path.insert(0, os.path.abspath(a.pkg))
    for m in [m for m in list(sys.modules) if m.startswith("cmbagent_lg")]:
        del sys.modules[m]
    import cmbagent_lg  # noqa: E402
    assert os.path.abspath(a.pkg) in os.path.abspath(cmbagent_lg.__file__), cmbagent_lg.__file__
    mods = (importlib.import_module("cmbagent_lg.self_debug.nodes"),
            importlib.import_module("cmbagent_lg.self_debug.schemas"),
            importlib.import_module("cmbagent_lg.context"),
            importlib.import_module("cmbagent_lg.planning.schemas"))
    if a.variant:
        apply_variant(a.variant, a.old_template)
    runs = Path(a.runs)
    sets = set(a.sets.split(","))
    cases = [c for c in json.loads(Path(a.cases).read_text()) if c.get("set") in sets]
    base = Path(tempfile.mkdtemp(prefix="replay_"))
    print(f"candidate: {cmbagent_lg.__file__}  arm: {a.arm}  cases: {len(cases)}", file=sys.stderr)

    if a.only_facts or a.dry:
        for c in cases:
            r = run_trial(mods, "none", c, runs, a.remote_root, base, 0, only_prompt=True)
            print(json.dumps({"run": r["run"], "step": r["step"], "set": r["set"],
                              "prompt_chars": r["prompt_chars"],
                              "script_facts": len(r.get("script_facts") or []),
                              "value_facts": len(r.get("value_facts") or [])}))
            if a.out:
                with open(a.out, "a") as fh:
                    fh.write(json.dumps(r) + "\n")
        shutil.rmtree(base, ignore_errors=True)
        return

    spent = collections.Counter()
    for item in filter(None, a.calls_used.split(",")):
        k, v = item.split("=")
        spent[k] = int(v)
    lock = threading.Lock()
    done = set()
    if a.out and os.path.exists(a.out):
        for line in Path(a.out).read_text().splitlines():
            r = json.loads(line)
            done.add((r["model"], r["run"], r["step"], r["trial"]))
            spent[r["model"]] += r.get("calls", 1)

    def work(model, case, trial):
        with lock:
            if spent[model] + 2 > a.max_calls:
                return None
            spent[model] += 1
        row = run_trial(mods, model, case, runs, a.remote_root, base, trial)
        row["arm"] = a.arm
        if case.get("reason") and row.get("fulfilled") is False:
            text = " ".join(row.get("unmet") or []) + " " + (row.get("feedback") or "")
            row["right_reason"] = bool(re.search(case["reason"], text, re.I | re.S))
        with lock:
            spent[model] += row.get("calls", 1) - 1
            if a.out:
                with open(a.out, "a") as fh:
                    fh.write(json.dumps(row) + "\n")
        v = "ERR" if "error" in row else ("ok " if row["fulfilled"] else "REJ")
        print(f"[{a.arm}] {model} {case['run']} s{case['step']} #{trial}: {v} "
              f"{row.get('seconds')}s", file=sys.stderr, flush=True)
        return row

    models = [m for m in a.models.split(",") if m]
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers * max(1, len(models))) as ex:
        futures = []
        for model in models:
            for case in cases:
                n = a.n_bad if (a.n_bad and case.get("set") == "bad") else a.n
                for trial in range(n):
                    if (model, case["run"], int(case["step"]), trial) in done:
                        continue
                    futures.append(ex.submit(work, model, case, trial))
        for f in futures:
            f.result()
    shutil.rmtree(base, ignore_errors=True)
    print("calls per model (this file):", dict(spent), file=sys.stderr)


if __name__ == "__main__":
    main()
