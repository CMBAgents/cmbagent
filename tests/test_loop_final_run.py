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

from test_loop_engineer import Scripted, _notes, box, call  # noqa: E402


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
    rec, _ = FR.load(tmp_path / "logs", 1)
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


def test_a_failed_run_is_sent_back_once_and_a_kept_reply_ends_the_loop(tmp_path, monkeypatch):
    """The loop runs the script (exit 3, shown); the model replies without a change and is sent back once; the same
    reply again is its account of why the step cannot be done, not a slip: the loop ends."""
    (tmp_path / "data").mkdir()
    bad = "if __name__ == '__main__':\n    print('x')\n    raise SystemExit(3)\n"
    res, model = run(tmp_path, monkeypatch, [call("write", path="codebase/step_1.py", content=bad)]
                     + [AIMessage(f"done {i}") for i in range(5)])
    assert res["stop"] == "done" and not res["final_run_ok"] and res["final_run_state"] == "failed"
    assert res["final_text"] == "done 2" and res["final_runs"] == 1 and len(model.replies) == 2
    assert sum("The last run of" in t for t in texts(model)) == 1


def test_the_send_backs_are_bounded(tmp_path, monkeypatch):
    """A model that changes the script each time but never makes it pass gets at most `_MAX_FINAL_RUN_TURNS`
    send-backs."""
    (tmp_path / "data").mkdir()
    replies = [call("write", path="codebase/step_1.py", content="raise SystemExit(3)\n")]
    for i in range(L._MAX_FINAL_RUN_TURNS + 2):
        replies += [AIMessage(f"done {i}"),
                    call("write", path="codebase/step_1.py", content=f"print({i})\nraise SystemExit(3)\n")]
    res, _ = run(tmp_path, monkeypatch, replies)
    assert res["final_runs"] == L._MAX_FINAL_RUN_TURNS and not res["final_run_ok"]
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
    assert "a file under codebase/ was added, removed or changed after the run (helpers.py)" in capsys.readouterr().err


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
    assert "does not match the loop's (attempt)" in capsys.readouterr().err


def test_the_engineer_node_offers_only_a_current_successful_run_of_its_script(tmp_path, monkeypatch):
    def fake_loop(res_extra):
        def f(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None, **kw):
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
    other = ctx(main_task="another run, planned in the same process and never executed")
    T.add(c, None, "router", 1.5)                                          # before the run directory is known
    T.add(c, None, "planning", 2.0)
    T.add(other, None, "planning", 100.0)
    _, rec = _final_run(tmp_path)
    T.claim(c, str(tmp_path))                                              # the run of `c` starts
    out = _execute(_state(tmp_path, offer=FR.summary(rec)), c, no_run=True, monkeypatch=monkeypatch)
    T.loop_done(c, str(tmp_path), 1, 1, {"wall_s": 30.0, "model_s": 20.0, "tool_s": 9.0, "final_run_s": 4.0,
                                         "compaction_s": 5.0, "compactions": 2, "model_calls": 4, "tool_calls": 6,
                                         "stop": "done", "final_run_state": "ok"})
    T.review_done(c, str(tmp_path), 3.0, {"review_rounds_done": 1})
    T.node_done("run_step", 50.0, ({"step_index": 1, "work_dir": str(tmp_path)}, SimpleNamespace(context=c)), {})
    d = json.loads((tmp_path / "logs" / "timing.json").read_text())
    assert d["phases"]["router"] == {"s": 1.5, "n": 1} and d["phases"]["planning"] == {"s": 2.0, "n": 1}
    ex = d["phases"]["executor"]
    assert ex["n"] == 1 and ex["reused"] == 1 and ex["reused_script_s"] == pytest.approx(rec["wall_s"], abs=1e-3)
    assert ex["s"] < 1.0                                    # the reused run's script time is not counted as spent
    run0 = d["steps"]["1"]["executor_runs"][0]
    assert run0["reused"] is True and run0["script_s"] == pytest.approx(out["execution_elapsed_s"], abs=1e-3)
    loop = d["steps"]["1"]["loops"][0]
    assert (loop["wall_s"], loop["model_s"], loop["tool_s"], loop["final_run_s"], loop["compaction_s"],
            loop["compactions"]) == (30.0, 20.0, 9.0, 4.0, 5.0, 2)
    assert d["review_rounds"] == [{"round": 1, "s": 3.0, "findings_step_inserted": False}]
    assert d["phases"]["review"] == {"s": 3.0, "n": 1} and d["steps"]["1"]["wall_s"] == 50.0
    assert d["total_s"] == pytest.approx(sum(v["s"] for v in d["phases"].values()), abs=1e-3)
    assert d["total_s"] == pytest.approx(1.5 + 2.0 + 3.0 + ex["s"], abs=1e-2)
    # another run's planning stays with that run; the default context writes nothing
    T.claim(other, str(tmp_path / "b"))
    assert json.loads((tmp_path / "b" / "logs" / "timing.json").read_text())["phases"]["planning"]["s"] == 100.0
    T.add(PlanContext(main_task="t"), str(tmp_path / "other"), "router", 1.0)
    assert not (tmp_path / "other").exists()


def test_a_timing_write_that_fails_never_fails_the_node(tmp_path, monkeypatch):
    from cmbagent_lg.workflow import run_timing as T

    monkeypatch.setattr(T, "_update", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    T.add(ctx(), str(tmp_path), "executor", 1.0)
    T.node_done("executor", 1.0, ({"work_dir": str(tmp_path), "step_number": 1}, SimpleNamespace(context=ctx())),
                {"execution_elapsed_s": 1.0})
    T.loop_done(ctx(), str(tmp_path), 1, 1, {})


def test_the_loop_reports_model_and_tool_time(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    slow_model = Scripted(replies=[
        call("write", path="codebase/step_1.py", content=GOOD),
        call("shell", command="sleep 0.3"),
        AIMessage("done"),
        AIMessage("checked"),
    ], seen=[])
    orig = slow_model._generate

    def slow(*a, **k):
        time.sleep(0.1)
        return orig(*a, **k)

    object.__setattr__(slow_model, "_generate", slow)
    monkeypatch.setattr(L, "loop_model", lambda c, m: slow_model)
    script = "import time\nif __name__ == '__main__':\n    time.sleep(0.4)\n    print('v')\n"
    slow_model.replies[0] = call("write", path="codebase/step_1.py", content=script)
    res = L.run_loop(ctx(), "SYSTEM", tmp_path, 1, 1)
    assert res["model_calls"] == 4 and res["model_s"] >= 0.4
    assert 0.3 <= res["tool_s"] < 1.0                          # the model's calls; the loop's own run is apart
    assert res["final_run_s"] >= 0.4 and res["final_run"]["by"] == "loop" and res["final_run_ok"]
    assert res["wall_s"] >= res["model_s"] + res["final_run_s"]


def test_the_whole_step_graph_takes_the_loops_run_and_judges_it(tmp_path, monkeypatch):
    """The self_debug graph in loop mode: the loop's final run reaches the evaluators as the step's run, the
    executor starts no process, and `logs/timing.json` holds the step's phases."""
    from cmbagent_lg.self_debug import nodes as sd_nodes
    from cmbagent_lg.self_debug.graph import graph
    from cmbagent_lg.self_debug.schemas import ExecutionVerdict, StepVerdict

    monkeypatch.delenv("CMBAGENT_LG_API_PREFLIGHT", raising=False)
    seen = {"after_loop": False, "popen": 0, "outcomes": []}

    def fake_loop(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None, **kw):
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


# ── review fixes: what the reuse covers, and how it is checked ──────────


CONFIGURED = ("import json\nif __name__ == '__main__':\n    n = json.load(open('codebase/conf/settings.json'))['n']\n"
              "    print('n', n)\n    json.dump({'n': n}, open('data/result.json', 'w'))\n")


def _offer(rec):
    return FR.summary(rec)


def test_a_changed_file_in_a_codebase_subdirectory_is_run_again(tmp_path, monkeypatch, capsys):
    """A configuration file under codebase/ changed after the final run: the loop runs the script again, and the
    executor does not take the old run."""
    (tmp_path / "codebase" / "conf").mkdir(parents=True)
    (tmp_path / "codebase" / "conf" / "settings.json").write_text('{"n": 100}')
    state, rec = _final_run(tmp_path, code=CONFIGURED)
    assert state == "ok"
    (tmp_path / "codebase" / "conf" / "settings.json").write_text('{"n": 100000}')
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "x", "codebase/step_1.py", shell_timeout=20, shell_timeout_max=30)
    b.final_runs.append(rec)
    st, _, why = b.final_run_state()
    assert st == "stale" and "conf/settings.json" in why
    out = _execute(_state(tmp_path, code=CONFIGURED, offer=_offer(rec)), ctx())
    assert out["execution_reused"] is None and "n 100000" in out["execution_stdout"]


def test_changes_the_manifest_walk_does_not_list_are_seen(tmp_path, monkeypatch, capsys):
    """Hidden files and tracker directories are skipped by the manifest walk; a change there after the run still
    makes the executor run the script."""
    for rel in (".state/marker", "mlruns/0/meta.yaml"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("before")
    for rel in (".state/marker", "mlruns/0/meta.yaml"):
        _, rec = _final_run(tmp_path)
        time.sleep(0.01)
        (tmp_path / rel).write_text("after the run")
        out = _execute(_state(tmp_path, offer=_offer(rec)), ctx())
        assert out["execution_reused"] is None, rel
        assert "files the manifest walk does not list" in capsys.readouterr().err


def test_a_run_directory_the_walk_cannot_list_whole_is_never_reused_but_ends_the_loop(tmp_path, monkeypatch,
                                                                                      capsys):
    """A directory over the walk's per-directory limit: the executor refuses the reuse, while the loop accepts its
    own successful run (no forced runs inside the loop)."""
    monkeypatch.setenv("CMBAGENT_LG_MANIFEST_MAX_DIR_ENTRIES", "20")
    (tmp_path / "data" / "tiles").mkdir(parents=True)
    for i in range(30):
        (tmp_path / "data" / "tiles" / f"t{i}.txt").write_text(str(i))
    res, model = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=GOOD),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("done"),
    ])
    assert res["final_run_ok"] and res["final_runs"] == 1 and res["final_text"] == "done"
    out = _execute(_state(tmp_path, offer=res["final_run"]), ctx())
    assert out["execution_reused"] is None
    assert "cannot be compared whole (the directory data/tiles has more entries" in capsys.readouterr().err


def test_a_walk_cut_at_its_file_cap_never_forces_runs_inside_the_loop(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CMBAGENT_LG_MANIFEST_MAX_FILES", "5")
    (tmp_path / "data").mkdir()
    for i in range(10):
        (tmp_path / f"f{i}.txt").write_text(str(i))
    res, _ = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=GOOD),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("done"),
    ])
    assert res["final_run_ok"] and res["final_runs"] == 1
    out = _execute(_state(tmp_path, offer=res["final_run"]), ctx())
    assert out["execution_reused"] is None and "cannot be compared whole" in capsys.readouterr().err


def test_a_symlinked_directory_prevents_reuse(tmp_path, monkeypatch, capsys):
    outside = tmp_path.parent / (tmp_path.name + "_outside")
    outside.mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "linked").symlink_to(outside, target_is_directory=True)
    _, rec = _final_run(tmp_path)
    out = _execute(_state(tmp_path, offer=_offer(rec)), ctx())
    assert out["execution_reused"] is None and "symlinked directory linked" in capsys.readouterr().err


ENV_SCRIPT = ("import os\nif __name__ == '__main__':\n    print('home', os.environ.get('HOME'))\n"
              "    print('key', os.environ.get('SAMPLE_SERVICE_API_KEY'))\n"
              "    print('backend', os.environ.get('MPLBACKEND'))\n")


def test_the_executor_runs_a_loop_step_under_the_loop_shells_policy(tmp_path, monkeypatch):
    """Same environment as the loop's run (no secret variables, the step's scratch HOME, the plotting backend);
    a one-shot step keeps the engine's environment."""
    monkeypatch.setenv("SAMPLE_SERVICE_API_KEY", "abcdefgh12345678")
    monkeypatch.delenv("MPLBACKEND", raising=False)
    (tmp_path / "data").mkdir()
    loop_out = _execute(_state(tmp_path, code=ENV_SCRIPT), ctx())["execution_stdout"]
    assert "key None" in loop_out and "backend Agg" in loop_out
    assert f"home {tmp_path}/logs/step_1_loop_outputs/home" in loop_out
    one = tmp_path / "one"
    (one / "data").mkdir(parents=True)
    one_out = _execute(_state(one, code=ENV_SCRIPT), PlanContext(main_task="t"))["execution_stdout"]
    assert "key abcdefgh12345678" in one_out and f"home {os.environ.get('HOME')}" in one_out


def test_a_changed_environment_prevents_reuse(tmp_path, monkeypatch, capsys):
    _, rec = _final_run(tmp_path)
    monkeypatch.setenv("SOME_SETTING_THE_SCRIPT_MAY_READ", "changed")
    out = _execute(_state(tmp_path, offer=_offer(rec)), ctx())
    assert out["execution_reused"] is None and "another environment" in capsys.readouterr().err


@pytest.mark.parametrize("tamper", ["stdout", "record", "missing_stream"])
def test_a_record_or_stream_changed_on_disk_is_not_trusted(tmp_path, monkeypatch, capsys, tamper):
    _, rec = _final_run(tmp_path)
    offer = _offer(rec)
    if tamper == "stdout":
        Path(rec["stdout_path"]).write_text("value 99\n")
    elif tamper == "missing_stream":
        Path(rec["stderr_path"]).unlink()
    else:
        path = FR.record_path(tmp_path / "logs", 1)
        d = json.loads(path.read_text())
        d["walk_before"] = {"files": {}}
        path.write_text(json.dumps(d))
    out = _execute(_state(tmp_path, offer=offer), ctx())
    assert out["execution_reused"] is None and "value 42" in out["execution_stdout"]
    err = capsys.readouterr().err
    assert ("is missing or was changed" in err) if tamper != "record" else ("not the one the loop wrote" in err)


def test_the_models_run_of_the_script_keeps_the_shell_default_timeout(tmp_path):
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_1.py").write_text("import time\ntime.sleep(3)\nprint('late')\n")
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "out", "codebase/step_1.py", shell_timeout=1, shell_timeout_max=30)
    t0 = time.time()
    out = b.shell("python codebase/step_1.py")
    assert "Timed out after 1 s" in out and time.time() - t0 < 2.9
    st, _, why = b.final_run_state()
    assert st == "stale" and "before the step's execution timeout" in why
    out = b.shell("python codebase/step_1.py", timeout_s=10)
    assert "late" in out and b.final_run_state()[0] == "ok"


def test_a_script_with_windows_line_endings_is_reusable(tmp_path, monkeypatch):
    crlf = GOOD.replace("\n", "\r\n")
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_1.py").write_bytes(crlf.encode())
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "step_1_loop_outputs" / "attempt_1", "codebase/step_1.py",
                  shell_timeout=20, shell_timeout_max=30, logs_dir=tmp_path / "logs")
    (tmp_path / "data").mkdir()
    b.shell("python codebase/step_1.py")
    state, rec, _ = b.final_run_state()
    assert state == "ok" and not rec["script_changed_during_run"]
    code = (tmp_path / "codebase" / "step_1.py").read_text()
    out = _execute(_state(tmp_path, code=code, offer=_offer(rec)), ctx(), no_run=True, monkeypatch=monkeypatch)
    assert out["execution_reused"] is not None


def test_a_final_run_that_cannot_finish_in_the_budget_left_is_not_started(tmp_path):
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_1.py").write_text(GOOD)
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "out", "codebase/step_1.py", shell_timeout=20, shell_timeout_max=30)
    b.final_runs.append({"wall_s": 500.0, "record_sha256": "x"})            # an earlier run of this loop took 500 s
    (tmp_path / "codebase" / "step_1.py").write_text(GOOD + "\n")          # since changed: stale
    notes = {k: "{script_path}" for k in ("final_run_failed", "final_run_by_loop", "final_run_ok_next",
                                          "final_run_fix_next")}
    stats = {"final_run_turns": 0, "final_run_s": 0.0}
    tr = L._Transcript(tmp_path / "t.jsonl")
    assert L._final_run_check(b, tr, notes, {"deadline": time.time() + 120}, stats) is None
    assert len(b.final_runs) == 1
    assert "shorter than the script needs" in (tmp_path / "t.jsonl").read_text()


# ── second review: paging, codebase writes, special files, prompt, small fixes ──


def test_read_pages_are_whole_and_their_headers_true(tmp_path):
    """Pages are sized in bytes, prefixes and header included, and never cut again by the result cap: every line of
    a long file with non-ASCII text appears once, under a header that names exactly the lines shown."""
    lines = [f"ligne {i}: équation à résoudre, ∑ αβγ {'é' * (i % 40)}" for i in range(1, 12001)]
    (tmp_path / "big.txt").write_text("\n".join(lines) + "\n")
    b = box(tmp_path)
    b.set_inline_cap(8000)
    tools = {t.name: t for t in L.make_tools(b, L._Transcript(None), _notes())}
    seen, offset, pages = [], 1, 0
    while offset:
        page = tools["read"].invoke({"path": "big.txt", "offset": offset})
        pages += 1
        assert len(page.encode()) <= 8000 + 2000 and "omitted" not in page
        head = page.splitlines()[0]
        first, last = (int(x) for x in head.split("lines ")[1].split(" of ")[0].split("-"))
        body = [ln for ln in page.splitlines()[1:] if not ln.startswith("[more lines")]
        assert [int(ln.split(":", 1)[0]) for ln in body] == list(range(first, last + 1))
        seen += body
        more = [ln for ln in page.splitlines() if ln.startswith("[more lines")]
        offset = int(more[0].split("offset ")[1].rstrip("]")) if more else None
    assert [s.split(": ", 1)[1] for s in seen] == lines and pages > 10


def test_a_script_that_writes_under_codebase_during_its_run_stays_current(tmp_path, monkeypatch):
    script = ("import time\nif __name__ == '__main__':\n"
              "    open('codebase/run_history.txt', 'a').write(str(time.time()) + '\\n')\n" + GOOD.split("\n", 1)[1])
    script = "import json\n" + script
    state, rec = _final_run(tmp_path, code=script)
    assert state == "ok", rec
    out = _execute(_state(tmp_path, code=script, offer=_offer(rec)), ctx(), no_run=True, monkeypatch=monkeypatch)
    assert out["execution_reused"] is not None


def test_a_pipe_under_codebase_never_hangs_and_prevents_reuse(tmp_path, monkeypatch, capsys):
    import threading

    (tmp_path / "codebase").mkdir()
    os.mkfifo(tmp_path / "codebase" / "pipe")
    os.mkfifo(tmp_path / "data_pipe")
    done = {}

    def work():
        done["final"] = _final_run(tmp_path)

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(30)
    assert not t.is_alive(), "hashing a pipe blocked"
    state, rec = done["final"]
    assert state == "ok" and rec["codebase_sha256"]["pipe"].startswith(FR.SPECIAL)
    ok, why = FR.still_current(rec, tmp_path, strict=True)
    assert not ok and "codebase/pipe cannot be compared" in why
    assert not rec["skipped_signature"]["complete"] and "special file data_pipe" in rec["skipped_signature"]["why"]


def test_a_desktop_metadata_file_does_not_make_a_finished_run_stale(tmp_path, monkeypatch):
    state, rec = _final_run(tmp_path)
    for rel in ("data/.DS_Store", ".DS_Store", "data/._result.json", ".git/index"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("metadata")
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "x", "codebase/step_1.py", shell_timeout=20, shell_timeout_max=30)
    b.final_runs.append(rec)
    assert b.final_run_state()[0] == "ok"
    out = _execute(_state(tmp_path, offer=_offer(rec)), ctx(), no_run=True, monkeypatch=monkeypatch)
    assert out["execution_reused"] is not None


def test_the_prompt_states_the_timeouts_and_the_output_size_the_code_uses(tmp_path, monkeypatch):
    seen = {}

    def fake_loop(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None, **kw):
        seen["system"], seen["inline"] = " ".join(system.split()), kw.get("inline_bytes")
        return {"final_text": "x", "stop": "done", "script_path": f"codebase/step_{n}.py"}

    monkeypatch.setattr(L, "run_loop", fake_loop)
    nodes.engineer.__wrapped__({"step": STEP, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0},
                               SimpleNamespace(context=ctx(code_execution_timeout=1200)))
    text = seen["system"]
    assert "It has the shell's default timeout (300 s) unless you give a longer `timeout_s`, up to the step's " \
           "execution timeout (1200 s)" in text
    assert "with the step's execution timeout (1200 s) unless you give a shorter" not in text
    assert f"{seen['inline'] // 1024} KB is cut" in text
    tools = L.make_tools(box(tmp_path), L._Transcript(None), _notes())
    assert "50 KB" not in next(t for t in tools if t.name == "read").description


def test_the_repeat_guard_holds_for_outputs_over_the_cap(tmp_path):
    (tmp_path / "many.txt").write_text("".join(f"match line {i} {'x' * 80}\n" for i in range(400)))
    b = box(tmp_path)
    b.set_inline_cap(8000)
    tools = {t.name: t for t in L.make_tools(b, L._Transcript(None), _notes())}
    for name, args in (("grep", {"pattern": "match", "path": "many.txt"}),
                       ("shell", {"command": "cat many.txt"})):
        outs = [tools[name].invoke(args) for _ in range(3)]
        assert "full output saved to" in outs[0] and "third identical" in outs[2], name
        tools["glob"].invoke({"pattern": "*.txt"})


def test_timing_loop_entries_carry_failed_and_dropped_summaries(tmp_path):
    from cmbagent_lg.workflow import run_timing as T

    T.loop_done(ctx(), str(tmp_path), 1, 1, {"compactions_failed": 2, "history_dropped": 1})
    loop = json.loads((tmp_path / "logs" / "timing.json").read_text())["steps"]["1"]["loops"][0]
    assert loop["compactions_failed"] == 2 and loop["history_dropped"] == 1


def test_equal_contexts_are_two_runs_for_the_timing(tmp_path):
    from cmbagent_lg.workflow import run_timing as T

    a, b = ctx(main_task="same task"), ctx(main_task="same task")
    assert a == b
    T.add(a, None, "router", 0.6)
    T.add(b, None, "router", 0.1)
    T.claim(b, str(tmp_path))
    assert json.loads((tmp_path / "logs" / "timing.json").read_text())["phases"]["router"] == {"s": 0.1, "n": 1}
