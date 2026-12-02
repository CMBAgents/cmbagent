"""The loop engineer's final run (`self_debug/final_run.py`) and the executor's use of it.

- The loop's stop rule: a step is done only after the script ran as the engine runs it (`python codebase/step_N.py`
  from the run directory, no arguments) to exit code 0 and nothing changed since. A model that stops without one
  gets the run made for it and sees the result; a failure, a crash at the script's last line included, is fixed
  inside the loop.
- The executor takes the recorded run instead of running the script again when the script has the recorded hash and
  the run directory is as the run left it; a changed script, a file changed after the run, or
  `loop_trust_final_run=False` makes it run the script. What it hands on (stdout, exit code, manifest, step history,
  `step_N.log`) is what a rerun gives.
- The default one-shot path is unchanged, and `logs/timing.json` is written only with the workflow layer on.

No network: the model is scripted.

    PYTHONPATH=. python -m pytest tests/test_loop_final_run.py
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Step
from cmbagent_lg.self_debug import final_run as FR
from cmbagent_lg.self_debug import loop_engineer as L
from cmbagent_lg.self_debug import nodes
from cmbagent_lg.self_debug.schemas import EngineerResponse

from test_loop_engineer import Scripted, call  # noqa: E402


@pytest.fixture(autouse=True)
def _local_execution(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def ctx(**kw):
    base = dict(main_task="t", engineer_mode="loop", engineer_loop_max_tool_calls=20, engineer_loop_max_wall_s=120,
                code_execution_timeout=60)
    base.update(kw)
    return PlanContext(**base)


def run(tmp_path, monkeypatch, replies, **kw):
    model = Scripted(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    res = L.run_loop(ctx(**kw), "SYSTEM", tmp_path, 1, 1)
    return res, model


def texts(model):
    return [" ".join(str(m.content).split()) for m in model.seen[-1]]


GOOD = ("import json\nif __name__ == '__main__':\n    v = 6 * 7\n    print('value', v)\n"
        "    json.dump({'value': v}, open('data/result.json', 'w'))\n    print('saved data/result.json')\n")
# Crashes at its last line, while writing the answer: a '%' in a notes string read as a format specifier.
LAST_LINE_CRASH = ("import json\nif __name__ == '__main__':\n    v = 6 * 7\n    print('value', v)\n"
                   "    json.dump({'value': v}, open('data/result.json', 'w'))\n"
                   "    open('data/notes.txt', 'w').write('error below 1% of %s' % v)\n")
STEP = Step(sub_task="Compute the value", sub_task_agent="engineer",
            bullet_points=["Write data/result.json with the value."])


# ── the loop's stop rule ─────────────────────────────────────────────────


def test_a_model_that_stops_without_running_gets_the_run_made_and_shown(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    res, model = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=GOOD),
        AIMessage("done"),                       # never ran it: the loop runs it and shows the output
        lambda msgs: AIMessage("checked" if "value 42" in str(msgs[-1].content) else "not shown"),
    ])
    assert res["final_text"] == "checked" and res["final_run_ok"] and res["final_run_state"] == "ok"
    assert res["final_run"]["by"] == "loop" and res["final_run"]["returncode"] == 0
    assert any("it was run for you" in t and "reply without a tool call" in t for t in texts(model))
    rec = FR.load(tmp_path / "logs", 1)
    assert rec["by"] == "loop" and rec["returncode"] == 0 and rec["script_sha256"] == FR.sha256_text(GOOD)
    assert [w["path"] for w in rec["written"]] == ["data/result.json"] and rec["written"][0]["sha256"]
    events = [json.loads(x) for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "final_run" and e["action"] == "run by the loop" for e in events)


def test_a_failure_of_the_loops_run_is_shown_and_fixed_in_the_loop(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    res, model = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=LAST_LINE_CRASH),
        AIMessage("done"),                                            # the loop runs it: it crashes
        lambda msgs: (call("edit", path="codebase/step_1.py", old_string="1% of %s", new_string="1%% of %s")
                      if "TypeError" in str(msgs[-1].content) or "ValueError" in str(msgs[-1].content)
                      else AIMessage("no traceback shown")),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("fixed and run"),
    ])
    assert res["final_text"] == "fixed and run" and res["final_run_ok"] and res["final_run"]["by"] == "model"
    assert any("The step is not done" in t for t in texts(model))
    assert (tmp_path / "data" / "notes.txt").read_text() == "error below 1% of 42"


def test_a_crash_at_the_last_line_is_caught_inside_the_loop(tmp_path, monkeypatch):
    """The model runs the script itself, sees it fail at its last line, and says it is done anyway: it is sent back,
    fixes the line with one edit and runs it again; the step ends with a successful, current final run."""
    (tmp_path / "data").mkdir()
    res, model = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=LAST_LINE_CRASH),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("done, the value is 42"),                       # its own final run failed: sent back
        lambda msgs: (call("edit", path="codebase/step_1.py", old_string="1% of %s", new_string="1%% of %s")
                      if "exited with code 1" in " ".join(str(msgs[-1].content).split()) else AIMessage("?")),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("done"),
    ])
    assert res["final_text"] == "done" and res["final_run_ok"] and res["final_runs"] == 2
    shown = [json.loads(x) for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    crash = next(e for e in shown if e["kind"] == "tool" and e["tool"] == "shell")
    assert "Traceback" in crash["output"] and "Exit code: 1" in crash["output"] and "--- stderr ---" in crash["output"]


def test_the_send_backs_are_bounded(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    bad = "if __name__ == '__main__':\n    print('x')\n    raise SystemExit(3)\n"
    res, _ = run(tmp_path, monkeypatch, [call("write", path="codebase/step_1.py", content=bad)]
                 + [AIMessage(f"done {i}") for i in range(L._MAX_FINAL_RUN_TURNS + 1)])
    assert res["stop"] == "done" and not res["final_run_ok"] and res["final_run_state"] == "failed"
    assert res["final_text"] == f"done {L._MAX_FINAL_RUN_TURNS}"


def test_a_change_after_the_final_run_makes_the_loop_run_it_again(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    res, model = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=GOOD),
        call("shell", command="python codebase/step_1.py"),
        call("write", path="data/extra.txt", content="probe output"),      # after the final run
        AIMessage("done"),
        AIMessage("checked again"),
    ])
    assert res["final_text"] == "checked again" and res["final_run_ok"] and res["final_runs"] == 2
    assert any("the run directory changed after the run (data/extra.txt)" in t for t in texts(model))


def test_only_the_engines_exact_command_is_a_final_run(tmp_path):
    root, script, py = tmp_path, tmp_path / "codebase" / "step_1.py", sys.executable
    for cmd in ("python codebase/step_1.py", "python3 ./codebase/step_1.py", f"{py} codebase/step_1.py",
                f"python {script}", "python 'codebase/step_1.py'"):
        assert FR.is_final_run_command(cmd, root, script, py), cmd
    for cmd in ("python codebase/step_1.py --fast", "python -u codebase/step_1.py", "cat codebase/step_1.py",
                "python codebase/step_1.py > out.txt", "cd data && python ../codebase/step_1.py",
                "python codebase/step_2.py", "timeout 10 python codebase/step_1.py", "python codebase/step_1.py; ls"):
        assert not FR.is_final_run_command(cmd, root, script, py), cmd


# ── the executor ─────────────────────────────────────────────────────────


def _final_run(tmp_path, code=GOOD):
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "codebase").mkdir(exist_ok=True)
    (tmp_path / "codebase" / "step_1.py").write_text(code)
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "step_1_loop_outputs" / "attempt_1", "codebase/step_1.py",
                  shell_timeout=20, shell_timeout_max=30, logs_dir=tmp_path / "logs", step_number=1, attempt=1)
    out = b.shell("python codebase/step_1.py")
    assert "recorded" in out
    state, rec, _ = b.final_run_state()
    return state, rec


def _state(tmp_path, code=GOOD, offer=None):
    st = {"current_code": EngineerResponse(python_code=code, code_explanation="x"), "step": STEP,
          "step_number": 1, "work_dir": str(tmp_path), "attempts": 1, "loop_written": []}
    if offer is not None:
        st["loop_final_run"] = offer
    return st


class _NoRun:
    """Popen that fails the test: the executor must not run the script."""

    def __init__(self, *a, **k):
        raise AssertionError("the executor ran the script again")


def _execute(state, c, no_run=False, monkeypatch=None):
    if not no_run:
        return nodes.executor(state, SimpleNamespace(context=c))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "Popen", _NoRun)
        return nodes.executor(state, SimpleNamespace(context=c))


def test_same_script_and_unchanged_run_directory_is_not_run_again(tmp_path, monkeypatch, capsys):
    state, rec = _final_run(tmp_path)
    assert state == "ok"
    out = _execute(_state(tmp_path, offer=FR.summary(rec)), ctx(), no_run=True, monkeypatch=monkeypatch)
    assert out["execution_reused"]["by"] == "model" and out["loop_final_run"] is None
    assert out["execution_returncode"] == 0 and not out["execution_timed_out"]
    assert "value 42" in out["execution_stdout"] and out["execution_elapsed_s"] == rec["wall_s"]
    assert [m["path"] for m in out["data_manifest"]] == ["data/result.json"]
    assert out["data_manifest_info"]["complete"] and out["data_manifest_info"]["started_ns"] == rec["started_ns"]
    log = (tmp_path / "codebase" / "step_1.log").read_text()
    assert log.startswith("# returncode=0 timed_out=False") and "value 42" in log
    manifest = json.loads((tmp_path / "logs" / "step_1_data_manifest.json").read_text())
    assert [f["path"] for f in manifest["files"]] == ["data/result.json"]
    hist = json.loads((tmp_path / "logs" / "step_1_history.json").read_text())
    assert hist["writes"]["data/result.json"][3] is True                 # a clean write, as after a real run
    assert "REUSED the loop's final run" in capsys.readouterr().err


def test_downstream_reads_the_same_as_after_a_rerun(tmp_path, monkeypatch):
    """The post-run check and the evaluators' inputs are those of a real run of the same script."""
    from cmbagent_lg.self_debug import output_postcondition as OP

    _, rec = _final_run(tmp_path)
    reused = _execute(_state(tmp_path, offer=FR.summary(rec)), ctx(), no_run=True, monkeypatch=monkeypatch)
    rerun_dir = tmp_path / "rerun"
    rerun_dir.mkdir()
    (rerun_dir / "data").mkdir()
    rerun = _execute(_state(rerun_dir), ctx())
    for k in ("execution_stdout", "execution_stderr", "execution_returncode", "execution_timed_out"):
        assert reused[k] == rerun[k], k
    assert [m["path"] for m in reused["data_manifest"]] == [m["path"] for m in rerun["data_manifest"]]
    pc = OP.output_postcondition.__wrapped__
    for d, out in ((tmp_path, reused), (rerun_dir, rerun)):
        verdict = pc({**_state(d), **out}, SimpleNamespace(context=ctx()))
        assert not verdict.get("output_postcondition_rejected"), verdict


def test_a_changed_script_is_run_again(tmp_path, monkeypatch, capsys):
    _, rec = _final_run(tmp_path)
    changed = GOOD.replace("6 * 7", "6 * 8")
    out = _execute(_state(tmp_path, code=changed, offer=FR.summary(rec)), ctx())
    assert "value 48" in out["execution_stdout"] and out["execution_reused"] is None
    assert out["loop_final_run"] is None
    assert "not reused (the script changed after the run)" in capsys.readouterr().err


def test_a_file_modified_after_the_final_run_makes_it_run_again(tmp_path, monkeypatch, capsys):
    _, rec = _final_run(tmp_path)
    time.sleep(0.01)
    (tmp_path / "data" / "result.json").write_text('{"value": 0}')
    out = _execute(_state(tmp_path, offer=FR.summary(rec)), ctx())
    assert out["execution_reused"] is None and json.loads((tmp_path / "data" / "result.json").read_text()) == \
        {"value": 42}
    assert "the run directory changed after the run (data/result.json)" in capsys.readouterr().err


def test_another_script_in_codebase_changed_makes_it_run_again(tmp_path, monkeypatch, capsys):
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "helpers.py").write_text("K = 7\n")
    _, rec = _final_run(tmp_path)
    (tmp_path / "codebase" / "helpers.py").write_text("K = 8\n")
    out = _execute(_state(tmp_path, offer=FR.summary(rec)), ctx())
    assert out["execution_reused"] is None
    assert "another script in codebase/" in capsys.readouterr().err


def test_the_setting_off_runs_the_script_again(tmp_path, monkeypatch, capsys):
    _, rec = _final_run(tmp_path)
    out = _execute(_state(tmp_path, offer=FR.summary(rec)), ctx(loop_trust_final_run=False))
    assert out["execution_reused"] is None and "value 42" in out["execution_stdout"]
    assert "loop_trust_final_run is off" in capsys.readouterr().err


def test_a_failed_final_run_is_never_reused(tmp_path, monkeypatch):
    state, rec = _final_run(tmp_path, code=LAST_LINE_CRASH)
    assert state == "failed"
    ok, why = FR.reusable(rec, tmp_path, LAST_LINE_CRASH, sys.executable)
    assert not ok and "did not succeed" in why


def test_an_offer_from_another_attempt_is_not_taken(tmp_path, monkeypatch, capsys):
    _, rec = _final_run(tmp_path)
    offer = {**FR.summary(rec), "attempt": 2}
    out = _execute(_state(tmp_path, offer=offer), ctx())
    assert out["execution_reused"] is None
    assert "no final run is recorded" in capsys.readouterr().err


def test_the_engineer_node_offers_only_a_current_successful_run_of_its_script(tmp_path, monkeypatch):
    def fake_loop(res_extra):
        def f(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None):
            (Path(work_dir) / "codebase" / f"step_{n}.py").write_text(GOOD)
            return {"final_text": "ok", "stop": "done", "script_path": f"codebase/step_{n}.py", "wall_s": 1.0,
                    **res_extra}
        return f

    eng = nodes.engineer.__wrapped__
    good = {"final_run_ok": True, "final_run": {"attempt": 1, "script_sha256": FR.sha256_text(GOOD), "by": "loop"}}
    for extra, offered in ((good, True), ({**good, "final_run_ok": False}, False),
                           ({**good, "final_run": {**good["final_run"], "script_sha256": "x"}}, False),
                           ({}, False)):
        monkeypatch.setattr(L, "run_loop", fake_loop(extra))
        out = eng({"step": STEP, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0},
                  SimpleNamespace(context=ctx()))
        assert (out["loop_final_run"] is not None) == offered, extra


# ── the default path and the timing record ───────────────────────────────


def test_the_one_shot_path_is_unchanged(tmp_path):
    c = PlanContext(main_task="t")
    assert c.engineer_mode == "one_shot" and c.loop_trust_final_run is True
    (tmp_path / "data").mkdir()
    out = nodes.executor(_state(tmp_path), SimpleNamespace(context=c))
    assert "value 42" in out["execution_stdout"]
    assert "loop_final_run" not in out and "execution_reused" not in out
    assert not (tmp_path / "logs" / "timing.json").exists()
    assert not (tmp_path / "logs" / "step_1_final_run.json").exists()


def test_timing_record_has_phases_steps_and_loops(tmp_path, monkeypatch):
    from cmbagent_lg.workflow import run_timing as T

    c = ctx()
    T._PENDING.clear()                                                     # another test's planning, held in-process
    T.add(c, None, "router", 1.5)                                          # before the run directory is known
    T.add(c, None, "planning", 2.0)
    _, rec = _final_run(tmp_path)
    _execute(_state(tmp_path, offer=FR.summary(rec)), c, no_run=True, monkeypatch=monkeypatch)
    T.loop_done(c, str(tmp_path), 1, 1, {"wall_s": 30.0, "model_s": 20.0, "tool_s": 9.0, "final_run_s": 0.0,
                                         "model_calls": 4, "tool_calls": 6, "stop": "done", "final_run_state": "ok"})
    T.review_done(c, str(tmp_path), 3.0, {"review_rounds_done": 1})
    d = json.loads((tmp_path / "logs" / "timing.json").read_text())
    assert d["phases"]["router"]["s"] == 1.5 and d["phases"]["planning"]["s"] == 2.0
    assert d["phases"]["executor"]["reused"] == 1 and d["steps"]["1"]["executor_runs"][0]["reused"] is True
    assert d["steps"]["1"]["loops"][0]["model_s"] == 20.0 and d["review_rounds"][0]["round"] == 1
    assert d["total_s"] == pytest.approx(sum(v["s"] for v in d["phases"].values()), abs=1e-3)
    T.add(PlanContext(main_task="t"), str(tmp_path / "other"), "router", 1.0)  # default context: nothing written
    assert not (tmp_path / "other").exists()


def test_the_loop_reports_model_and_tool_time(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    res, _ = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=GOOD),
        call("shell", command="sleep 0.3"),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("done"),
    ])
    assert res["tool_s"] >= 0.3 and res["model_s"] >= 0 and res["final_run_s"] == 0
    assert res["final_run_ok"] and res["final_run"]["by"] == "model"


def test_a_run_cut_by_a_short_timeout_is_made_again_with_the_engines(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    slow = "import time\nif __name__ == '__main__':\n    time.sleep(1.5)\n    print('slow value 7')\n"
    res, model = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=slow),
        call("shell", command="python codebase/step_1.py", timeout_s=1),
        AIMessage("done"),
        AIMessage("checked"),
    ])
    assert res["final_text"] == "checked" and res["final_run_ok"] and res["final_runs"] == 2
    assert any("stopped at 1 s, before the step's execution timeout" in t for t in texts(model))


def test_the_whole_step_graph_takes_the_loops_run_and_judges_it(tmp_path, monkeypatch):
    """The self_debug graph in loop mode: the loop's final run reaches the evaluators as the step's run, the
    executor starts no process, and `logs/timing.json` holds the step's phases."""
    from cmbagent_lg.self_debug import nodes as sd_nodes
    from cmbagent_lg.self_debug.graph import graph
    from cmbagent_lg.self_debug.schemas import ExecutionVerdict, StepVerdict

    monkeypatch.delenv("CMBAGENT_LG_API_PREFLIGHT", raising=False)
    seen = {"after_loop": False, "popen": 0, "outcomes": []}

    def fake_loop(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None):
        b = L.Toolbox(work_dir, Path(logs_dir) / f"step_{n}_loop_outputs" / f"attempt_{attempt}",
                      f"codebase/step_{n}.py", shell_timeout=20, shell_timeout_max=30, logs_dir=logs_dir,
                      step_number=n, attempt=attempt)
        b.write(f"codebase/step_{n}.py", GOOD)
        b.shell(f"python codebase/step_{n}.py")
        state, rec, _ = b.final_run_state()
        seen["after_loop"] = True
        return {"final_text": "value 42 written", "stop": "done", "script_path": f"codebase/step_{n}.py",
                "wall_s": 1.0, "model_s": 0.5, "tool_s": 0.4, "final_run_s": 0.0, "written": ["data/result.json"],
                "final_run_ok": state == "ok", "final_run": FR.summary(rec), "final_run_state": state}

    class _Critic:
        schema = None

        def with_structured_output(self, schema):
            self.schema = schema
            return self

        def invoke(self, msgs, config=None):
            if self.schema is ExecutionVerdict:
                seen["outcomes"].append(msgs[0].content)
                return ExecutionVerdict(status="success")
            return StepVerdict(fulfilled=True)

    real_popen = subprocess.Popen

    def counting(*a, **k):
        if seen["after_loop"]:
            seen["popen"] += 1
        return real_popen(*a, **k)

    monkeypatch.setattr(L, "run_loop", fake_loop)
    monkeypatch.setattr(sd_nodes, "_critic", lambda _c: _Critic())
    monkeypatch.setattr(subprocess, "Popen", counting)
    (tmp_path / "data").mkdir()
    c = ctx(enable_preflight=False, enable_intent_gate=False, vlm_enabled=False, max_n_attempts=2,
            enable_api_preflight=False)
    out = graph.invoke({"step": STEP, "step_number": 1, "work_dir": str(tmp_path)}, context=c)
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 1
    assert seen["popen"] == 0, "the executor ran the script again"
    assert out["execution_reused"]["by"] == "model" and "value 42" in out["execution_stdout"]
    assert len(seen["outcomes"]) == 1 and "value 42" in seen["outcomes"][0]
    t = json.loads((tmp_path / "logs" / "timing.json").read_text())
    assert {"engineer", "executor", "evaluators", "checks"} <= set(t["steps"]["1"]["phases"])
    assert t["phases"]["executor"]["reused"] == 1 and t["steps"]["1"]["loops"][0]["model_s"] == 0.5


def test_an_earlier_runs_final_run_and_timing_are_set_aside(tmp_path):
    from cmbagent_lg.deep_research.nodes import _set_aside_loop_logs
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "step_1_final_run.json").write_text("{}")
    (logs / "timing.json").write_text("{}")
    _set_aside_loop_logs(str(tmp_path))
    assert not (logs / "step_1_final_run.json").exists() and not (logs / "timing.json").exists()
    assert len(list(logs.glob("earlier_run_*/timing.json"))) == 1
