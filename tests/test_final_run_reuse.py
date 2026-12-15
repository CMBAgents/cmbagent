"""A run of the step's script that would repeat an unchanged earlier one is not made again.

A full run of one benchmark case's script read about 300 GB; the loop ran it as a probe, as its own full run, as an
"independent" recomputation and again as the final run, about 990 s of its 1,338 s. Now, when the model runs the
step's script as the engine runs it (`final_run.final_run_form`) and the last such run exited 0 and nothing it
depends on changed since (the script, every file under `codebase/`, the run directory: `final_run.still_current`,
strict), the recorded output is shown with a note and that run stays the final run; `FORCE_RUN=1` runs it anyway.
Each reuse is recorded (`reused_final_runs` in the loop's end record, summed in `loop_totals`). The loop's prompt gets
one generic line on what a full recomputation costs. No network: the model is scripted.

    PYTHONPATH=. python -m pytest tests/test_final_run_reuse.py
"""

import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug import final_run as _fr
from cmbagent_lg.self_debug import loop_engineer as L

from test_loop_engineer import Scripted, call, ctx  # noqa: E402

NOTE = "Not run again"
SCRIPT = ("import os, helper\nif __name__ == '__main__':\n    os.makedirs('data', exist_ok=True)\n"
          "    open('data/out.txt', 'w').write(str(helper.VALUE))\n    print('value', helper.VALUE)\n")


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def _setup(tmp_path, script=SCRIPT):
    (tmp_path / "codebase").mkdir(exist_ok=True)
    (tmp_path / "codebase" / "helper.py").write_text("VALUE = 7\n")
    (tmp_path / "codebase" / "step_1.py").write_text(script)
    b = L.Toolbox(tmp_path, tmp_path / "logs" / "out", "codebase/step_1.py", shell_timeout=30, shell_timeout_max=60)
    return b


def test_an_unchanged_script_is_not_run_again(tmp_path):
    b = _setup(tmp_path)
    first = b.shell("python codebase/step_1.py")
    assert "value 7" in first and NOTE not in first and len(b.final_runs) == 1
    time.sleep(0.05)
    again = b.shell(f"cd {tmp_path.resolve()} && time python codebase/step_1.py 2>&1 | tail -5")
    assert "value 7" in again and NOTE in again and _fr.FORCE_PREFIX in again
    assert len(b.final_runs) == 1 and b.final_run_state()[0] == "ok"
    r = b.reused_final_runs
    assert len(r) == 1 and r[0]["command"].endswith("tail -5") and r[0]["seconds"] >= 0
    assert r[0]["run_ended"] == b.final_runs[0]["ended"]


@pytest.mark.parametrize("change", ["script", "codebase_module", "run_dir_module", "output"])
def test_a_change_runs_it_again(tmp_path, change):
    b = _setup(tmp_path)
    (tmp_path / "local_mod.py").write_text("X = 1\n")
    b.shell("python codebase/step_1.py")
    time.sleep(1.1)                                    # mtimes of the run directory's files
    if change == "script":
        (tmp_path / "codebase" / "step_1.py").write_text(SCRIPT + "# edited\n")
    elif change == "codebase_module":
        (tmp_path / "codebase" / "helper.py").write_text("VALUE = 8\n")
    elif change == "run_dir_module":
        (tmp_path / "local_mod.py").write_text("X = 2\n")
    else:
        (tmp_path / "data" / "out.txt").write_text("tampered")
    out = b.shell("python codebase/step_1.py")
    assert NOTE not in out and len(b.final_runs) == 2 and b.reused_final_runs == []


def test_the_force_prefix_runs_it_again(tmp_path):
    b = _setup(tmp_path)
    b.shell("python codebase/step_1.py")
    form = _fr.final_run_form(f"{_fr.FORCE_PREFIX} python codebase/step_1.py", tmp_path, b.script, sys.executable)
    assert form["force"] is True
    out = b.shell(f"{_fr.FORCE_PREFIX} python codebase/step_1.py")
    assert NOTE not in out and "value 7" in out and len(b.final_runs) == 2
    assert "force" not in _fr.final_run_form("python codebase/step_1.py", tmp_path, b.script, sys.executable)


def test_a_failed_previous_run_runs_it_again(tmp_path):
    b = _setup(tmp_path, "raise SystemExit(3)\n")
    b.shell("python codebase/step_1.py")
    out = b.shell("python codebase/step_1.py")
    assert NOTE not in out and len(b.final_runs) == 2


def test_reuse_off_always_runs(tmp_path):
    b = _setup(tmp_path)
    b.reuse_unchanged = False
    b.shell("python codebase/step_1.py")
    b.shell("python codebase/step_1.py")
    assert len(b.final_runs) == 2 and b.reused_final_runs == []


def _run(tmp_path, monkeypatch, replies, **kw):
    model = Scripted(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    return L.run_loop(ctx(**kw), "SYSTEM", tmp_path, 1, 1)


def test_the_loop_records_each_reuse(tmp_path, monkeypatch):
    _setup(tmp_path)
    res = _run(tmp_path, monkeypatch, [call("shell", command="python codebase/step_1.py"),
                                       call("shell", command="python codebase/step_1.py 2>&1 | tail -3"),
                                       AIMessage("done")])
    assert res["final_run_ok"] and res["final_runs"] == 1 and len(res["reused_final_runs"]) == 1
    end = json.loads((tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()[-1])
    assert end["reused_final_runs"][0]["command"] == "python codebase/step_1.py 2>&1 | tail -3"
    from cmbagent_lg.self_debug import nodes as sd

    tot = sd._add_loop_totals(None, res)
    tot = sd._add_loop_totals(tot, res)
    assert tot["reused_final_runs"] == 2 and tot["reused_final_run_s"] == 2 * res["reused_final_runs"][0]["seconds"]


def test_without_a_reuse_the_records_are_those_of_before(tmp_path, monkeypatch):
    _setup(tmp_path)
    res = _run(tmp_path, monkeypatch, [call("shell", command="python codebase/step_1.py"), AIMessage("done")])
    assert "reused_final_runs" not in res
    from cmbagent_lg.self_debug import nodes as sd

    assert "reused_final_runs" not in sd._add_loop_totals(None, res)


def test_the_setting_reaches_the_loop(tmp_path, monkeypatch):
    _setup(tmp_path)
    res = _run(tmp_path, monkeypatch, [call("shell", command="python codebase/step_1.py"),
                                       call("shell", command="python codebase/step_1.py 2>&1 | tail -3"),
                                       AIMessage("done")], engineer_loop_reuse_unchanged_run=False)
    assert res["final_runs"] == 2 and "reused_final_runs" not in res


LINES = ("- A check that recomputes the whole result costs as much as the run itself: check a subset, or invariants of "
         "the\n  outputs, unless recomputing everything is the point of the check.\n"
         "- Put the checks that support the delivered values in the step's script and print their results: checks run "
         "in\n  separate scripts are not seen by the evaluator of the step.\n")


def test_the_prompt_gains_its_lines_and_nothing_else(monkeypatch):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import prompts as P

    habits = P.LOOP_ENGINEER_YAML["habits"]
    assert habits.count(LINES) == 1
    facts = {"script_path": "codebase/step_1.py", "scratch_dir": "codebase/step_1_scratch", "shell_timeout": 60,
             "shell_timeout_max": 120, "max_lines": 2000, "max_kb": 50, "max_tool_calls": 10, "max_wall_min": 5}
    step = Step(sub_task="s", sub_task_agent="engineer", bullet_points=["b"])
    c = PlanContext(main_task="t", engineer_mode="loop")
    now = P.loop_engineer_instructions(c, step, "", facts)
    monkeypatch.setitem(P.LOOP_ENGINEER_YAML, "habits", habits.replace(LINES, ""))
    before = P.loop_engineer_instructions(c, step, "", facts)
    assert now.count(LINES) == 1 and now.replace(LINES, "", 1) == before
    # Without the habits section (the ablation) the prompt has neither line.
    off = PlanContext(main_task="t", engineer_mode="loop", engineer_loop_habits=False)
    text = P.loop_engineer_instructions(off, step, "", facts)
    assert "recomputes the whole result" not in text and "print their results" not in text


def test_the_single_session_step_asks_for_printed_checks_in_the_final_script():
    from cmbagent_lg.workflow.router import WORKFLOW_YAML

    bullets = WORKFLOW_YAML["single_bullets"]
    assert any("checks run in separate scripts are not seen by the evaluator" in b for b in bullets)
    assert any("on a subset of the data, or through invariants of the outputs" in b for b in bullets)


# ── the command's own stream outputs (`final_run.absorb_stream_outputs`) ──


def _executor_would_reuse(b, tmp_path):
    rec = b.final_runs[-1]
    on_disk, digest = _fr.load(b.logs_dir, 1)
    current, why = _fr.still_current(on_disk, tmp_path, script=b.script, strict=True)
    return current and digest == rec["record_sha256"], why


@pytest.mark.parametrize("command,log", [
    ("python codebase/step_1.py > run.log 2>&1", "run.log"),
    ("python codebase/step_1.py 2>&1 | tee run.log", "run.log"),
    ("python codebase/step_1.py 2>&1 | tee -a logs_run.txt | tail -3", "logs_run.txt"),
])
def test_what_the_commands_own_streams_write_is_part_of_the_run(tmp_path, command, log):
    b = _setup(tmp_path)
    out = b.shell(command)
    assert (tmp_path / log).read_text().strip() == "value 7"
    assert b.final_run_state()[0] == "ok"
    ok, why = _executor_would_reuse(b, tmp_path)
    assert ok, why
    assert b.final_runs[-1]["stream_outputs"][0]["path"] == log
    again = b.shell(command)                                   # unchanged: not run again
    assert NOTE in again and len(b.final_runs) == 1
    assert _executor_would_reuse(b, tmp_path)[0]


def test_a_later_edit_of_that_log_is_a_change(tmp_path):
    b = _setup(tmp_path)
    b.shell("python codebase/step_1.py > run.log 2>&1")
    time.sleep(1.1)
    b.shell("echo appended by another command >> run.log")
    assert b.final_run_state()[0] == "stale" and not _executor_would_reuse(b, tmp_path)[0]
    out = b.shell("python codebase/step_1.py > run.log 2>&1")
    assert NOTE not in out and len(b.final_runs) == 2


def test_another_change_in_the_same_moment_keeps_the_run_stale(tmp_path):
    from cmbagent_lg.self_debug import final_run as F

    b = _setup(tmp_path)
    rec = b.final_run(30, by="model")
    time.sleep(1.1)
    (tmp_path / "run.log").write_text("log")
    (tmp_path / "data" / "other.txt").write_text("not the command's")
    res = F.absorb_stream_outputs(rec, tmp_path, b.script, b.logs_dir, 1, ["run.log"])
    assert "not_absorbed" in res and "data/other.txt" in res["not_absorbed"]
    assert "stream_outputs" not in rec


# ── a run of the step's script after other commands (`final_run.prefixed_final_run`) ──

EDIT = "sed -i.bak 's/VALUE)$/VALUE * 2)/' codebase/step_1.py"


def test_prefixed_forms(tmp_path):
    b = _setup(tmp_path)
    root = tmp_path.resolve()
    ok = ["sed -i 's/max_workers=12/max_workers=16/' codebase/step_1.py && time python codebase/step_1.py 2>&1 | tail -60",
          f"{EDIT} && time python codebase/step_1.py 2>&1 | tail -60",
          f"cd {root} && {EDIT} && python codebase/step_1.py",
          f"{EDIT}; timeout 900 python codebase/step_1.py > run.log 2>&1; echo EXIT=$?",
          f"mkdir -p data/x && cd {root} && python codebase/step_1.py | tail -5"]
    for c in ok:
        split = _fr.prefixed_final_run(c, tmp_path, b.script, sys.executable)
        assert split is not None and split["form"] is not None, c
    assert _fr.prefixed_final_run(ok[3], tmp_path, b.script, sys.executable)["form"]["timeout_s"] == 900
    refused = [f"export N=4 && python codebase/step_1.py", f"N=4; python codebase/step_1.py",
               f"cd /tmp && {EDIT} && python codebase/step_1.py", f"{EDIT} || python codebase/step_1.py",
               f"sleep 100 & python codebase/step_1.py", f"{EDIT} && python codebase/step_1.py --fast",
               "python codebase/step_1.py"]
    for c in refused:
        assert _fr.prefixed_final_run(c, tmp_path, b.script, sys.executable) is None, c


@pytest.mark.parametrize("command", [
    f"{EDIT} && time python codebase/step_1.py 2>&1 | tail -60",
    "cd {root} && " + EDIT + " && python codebase/step_1.py",
    EDIT + " && timeout 120 python codebase/step_1.py 2>&1 | tail -5",
])
def test_the_run_after_an_edit_is_the_final_run_and_is_not_repeated(tmp_path, command):
    b = _setup(tmp_path)
    out = b.shell(command.format(root=tmp_path.resolve()))
    assert "value 14" in out and len(b.final_runs) == 1 and b.final_run_state()[0] == "ok"
    assert b.final_runs[0]["script_sha256"] == _fr.sha256_text((tmp_path / "codebase" / "step_1.py").read_text())
    later = b.shell("python codebase/step_1.py > codebase/step_1_scratch/final_run.log 2>&1")
    assert NOTE in later and len(b.final_runs) == 1


def test_a_failed_command_before_the_run_stops_it(tmp_path):
    b = _setup(tmp_path)
    out = b.shell("false && python codebase/step_1.py")
    assert b.final_runs == [] and "Exit code: 1" in out
    b.shell("false; python codebase/step_1.py")
    assert len(b.final_runs) == 1
