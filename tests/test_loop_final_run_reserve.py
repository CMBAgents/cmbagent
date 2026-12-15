"""The loop's final run under its wall budget.

A benchmark found four loops that ended on their wall budget without a final run: each ran its script in full
several times as `cd <run dir> && time python codebase/step_N.py 2>&1 | tail -60` (not recognised as the final run),
explored further, and started a last run the deadline cut short; the executor then ran the script once more (770 s
on one case). Now:
- a command that runs the script as the engine does, wrapped only in `cd <run dir>`, `time`, `timeout N`, `2>&1` and
  one `| tail -N` / `| head -N`, is run and recorded as the final run;
- a run cut short at the wall budget's end does not replace an earlier successful run that is still current;
- the wall budget keeps a reserve for the final run (1.25 times the latest full run plus a minute, at least a tenth
  of the budget): near it the model is told once to make its final run, other commands are cut to end before it,
  and at it the loop stops the model and runs the script itself.
No network: the model is scripted.

    PYTHONPATH=. python -m pytest tests/test_loop_final_run_reserve.py
"""

import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.self_debug import final_run as _fr
from cmbagent_lg.self_debug import loop_engineer as L

from test_loop_engineer import Scripted, call, ctx  # noqa: E402


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


GOOD = "import os\nif __name__ == '__main__':\n    os.makedirs('data', exist_ok=True)\n    print('result 7')\n"


def _script(tmp_path, text=GOOD):
    (tmp_path / "codebase").mkdir(exist_ok=True)
    p = tmp_path / "codebase" / "step_1.py"
    p.write_text(text)
    return p


@pytest.mark.parametrize("cmd,expected", [
    ("python codebase/step_1.py", {}),
    ("cd {root} && time python codebase/step_1.py 2>&1 | tail -60", {"filter": "tail -60"}),
    ("cd {root}/; python3 codebase/step_1.py | head -n 20", {"filter": "head -n 20"}),
    ("timeout 900 python codebase/step_1.py 2>&1 | tail -40", {"timeout_s": 900}),
    ("cd {root} && timeout 600s python {root}/codebase/step_1.py", {"timeout_s": 600}),
    ("python codebase/step_1.py 2>&1 | grep -v Warning | tail -5", {"filter": "grep -v Warning | tail -5"}),
    ('python codebase/step_1.py; echo "EXIT=$?"', {"after": 'echo "EXIT=$?"'}),
    ("python codebase/step_1.py > codebase/step_1_scratch/run.log 2>&1; tail -5 codebase/step_1_scratch/run.log",
     {"redirect": [(">", "codebase/step_1_scratch/run.log")], "after": "tail -5 codebase/step_1_scratch/run.log"}),
    ("cd . && python codebase/step_1.py", {}),
    ("cd /tmp && python codebase/step_1.py", None),
    ("python codebase/step_1.py --fast", None),
    ("python codebase/step_2.py", None),
    ("python -c 'print(1)'", None),
    ("rm -f data/x.csv && python codebase/step_1.py", None),
    ("python codebase/step_1.py && python other.py", None),
    ("python codebase/step_1.py | python -c 'import sys'", None),
    ("python codebase/step_1.py < input.txt", None),
])
def test_final_run_form(tmp_path, cmd, expected):
    script = _script(tmp_path)
    form = _fr.final_run_form(cmd.format(root=tmp_path.resolve()), tmp_path, script, sys.executable)
    if expected is None:
        assert form is None
    else:
        assert form is not None and all(form[k] == v for k, v in expected.items()), form


def _box(tmp_path, **kw):
    args = dict(shell_timeout=20, shell_timeout_max=30)
    args.update(kw)
    return L.Toolbox(tmp_path, tmp_path / "logs" / "out", "codebase/step_1.py", **args)


def test_a_wrapped_full_run_is_recorded_as_the_final_run(tmp_path):
    _script(tmp_path)
    b = _box(tmp_path)
    out = b.shell(f"cd {tmp_path.resolve()} && time python codebase/step_1.py 2>&1 | tail -60")
    assert "result 7" in out and "recorded as the step's final run" in out and "Wall time" in out
    assert len(b.final_runs) == 1 and b.final_run_state()[0] == "ok"
    assert b.script_runs[-1]["by"] == "final_run"


def test_probes_that_name_the_script_are_not_runs_of_it(tmp_path):
    _script(tmp_path)
    b = _box(tmp_path)
    b.shell("grep -n result codebase/step_1.py")
    b.shell("python -c \"print(open('codebase/step_1.py').read()[:5])\"")
    assert b.script_runs == []
    b.shell("python codebase/step_1.py --check")
    assert len(b.script_runs) == 1 and b.script_runs[0]["by"] == "shell"


def test_a_run_cut_short_does_not_replace_a_current_successful_one(tmp_path):
    _script(tmp_path)
    b = _box(tmp_path)
    b.shell("python codebase/step_1.py")
    assert b.final_run_state()[0] == "ok"
    b.final_runs.append(dict(b.final_runs[-1], returncode=-15, timed_out=True, timeout_s=5, record_sha256="cut"))
    state, rec, _ = b.final_run_state()
    assert state == "ok" and rec is b.final_runs[0]


def test_expected_run_and_reserve(tmp_path):
    b = _box(tmp_path, shell_timeout_max=3600)
    b.wall_budget = 5400.0
    assert b.expected_run_s() == 0 and b.final_run_reserve() == 540 + 60
    b.script_runs += [{"wall_s": 1427.0, "timed_out": False}, {"wall_s": 545.0, "timed_out": False}]
    assert b.expected_run_s() == 545.0 and b.final_run_reserve() == pytest.approx(1.25 * 545 + 60)
    b.script_runs.append({"wall_s": 900.0, "timed_out": True})
    assert b.expected_run_s() == 900.0
    b.shell_timeout_max = 300
    assert b.final_run_reserve() == 360
    b.wall_budget = 120.0
    assert b.final_run_reserve() == 60


def test_other_commands_are_cut_to_end_before_the_reserve(tmp_path):
    _script(tmp_path)
    b = _box(tmp_path, shell_timeout=60, shell_timeout_max=60)
    b.wall_budget = 100.0
    b.deadline = time.time() + 62                     # reserve = min(10 + 60, 60 + 60, 50) = 50 s: 12 s are left
    t0 = time.time()
    out = b.shell("sleep 30; echo never")
    assert time.time() - t0 < 25 and "never" not in out and "kept for it" in out


def _limits(left):
    return {"deadline": time.time() + left, "start": time.time(), "tool_calls": 100, "tokens": 10 ** 9}


def test_the_reserve_check_notes_then_stops(tmp_path):
    _script(tmp_path)
    b = _box(tmp_path, shell_timeout_max=3600)
    b.wall_budget = 5400.0
    b.script_runs.append({"wall_s": 545.0, "timed_out": False})          # reserve 741 s, notice 540 s before it
    notes = {"final_run_reserve": "{script_path} {left_min} {expected_s} {reserve_min} {timeout_s}"}
    tr = L._Transcript(tmp_path / "t.jsonl")
    stats = {}
    assert L._reserve_check(b, tr, notes, _limits(2000), stats) is None
    first = L._reserve_check(b, tr, notes, _limits(1230), stats)
    assert "codebase/step_1.py 20 545 12 3600" in first["messages"][0].content
    assert L._reserve_check(b, tr, notes, _limits(1100), stats) is None           # told once
    assert L._reserve_check(b, tr, notes, _limits(700), stats) == {"jump_to": "end"}
    assert stats["stop"] == "wall-time reserve"


def test_no_reserve_after_a_current_successful_final_run(tmp_path):
    _script(tmp_path)
    b = _box(tmp_path)
    b.wall_budget = 5400.0
    b.shell("python codebase/step_1.py")
    assert L._reserve_check(b, L._Transcript(None), {"final_run_reserve": ""}, _limits(10), {}) is None


def test_the_loop_stops_at_the_reserve_and_makes_the_final_run(tmp_path, monkeypatch):
    replies = [call("write", path="codebase/step_1.py", content=GOOD),
               call("glob", pattern="*"),          # never reached: the reserve stops the loop first
               AIMessage("done")]
    model = Scripted(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    monkeypatch.setattr(L.Toolbox, "final_run_reserve", lambda self: 10 ** 6)
    res = L.run_loop(ctx(engineer_loop_max_wall_s=600), "SYSTEM", tmp_path, 1, 1)
    assert res["stop"] == "wall-time reserve" and res["final_run_ok"] and res["final_runs"] == 1
    events = [json.loads(x) for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "final_run" and "reserve" in e["action"] for e in events)
    assert model.replies and len(model.seen) == 1


def test_a_wrapped_run_writes_its_log_and_shows_what_follows(tmp_path):
    _script(tmp_path, GOOD.replace("print('result 7')", "print('result 7'); import sys; sys.exit(3)"))
    b = _box(tmp_path)
    out = b.shell('python codebase/step_1.py > codebase/step_1_scratch/run.log 2>&1; echo "EXIT=$?"; '
                  "tail -3 codebase/step_1_scratch/run.log")
    assert "EXIT=3" in out and "result 7" in out and "Exit code: 3" in out
    assert (tmp_path / "codebase" / "step_1_scratch" / "run.log").read_text().strip() == "result 7"
    assert len(b.final_runs) == 1 and b.final_run_state()[0] == "failed"


def test_a_filtered_run_shows_the_filtered_output(tmp_path):
    _script(tmp_path, "if __name__ == '__main__':\n    for i in range(50):\n        print('row', i)\n")
    b = _box(tmp_path)
    out = b.shell("python codebase/step_1.py 2>&1 | tail -2")
    assert "row 49" in out and "row 10" not in out and b.final_run_state()[0] == "ok"
