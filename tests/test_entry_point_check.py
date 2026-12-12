"""A script that defines `main()` (or a run function) and never calls it at module level exits 0 and prints nothing.
The run is then given a precise diagnosis instead of a model's guess at an empty output: by the code gate when the
workflow layer is on (no model call; with the layer off the gate is the model's, as before) and by the loop engineer
when its final run is such a run (the model is sent back once with the diagnosis). No network.

    PYTHONPATH=. python -m pytest tests/test_entry_point_check.py
"""

import os
import sys
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Step
from cmbagent_lg.self_debug import loop_engineer as L
from cmbagent_lg.self_debug import nodes as sd_nodes
from cmbagent_lg.self_debug.schemas import EngineerResponse, ExecutionVerdict
from cmbagent_lg.self_debug.static_preflight import (silent_entry_point_diagnosis, uncalled_entry_point)

from test_loop_engineer import Scripted, call, ctx  # noqa: E402


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


UNCALLED = "import json\n\n\ndef helper(x):\n    return x\n\n\ndef main():\n    print('result 1')\n"


@pytest.mark.parametrize("code,expected", [
    (UNCALLED, "main"),
    (UNCALLED + "\nif __name__ == '__main__':\n    main()\n", None),
    (UNCALLED + "\nimport sys\nif __name__ == '__main__':\n    sys.exit(main())\n", None),
    ("import asyncio\nasync def main():\n    print(1)\nasyncio.run(main())\n", None),
    ("def run_analysis():\n    print(1)\n", "run_analysis"),
    ("def analysis_main():\n    print(1)\n", "analysis_main"),
    ("def compute():\n    print(1)\n", None),                     # not an entry-point name
    ("def main():\n    print(1)\nimport fire\nfire.Fire(main)\n", None),
    ("def main():\n    print(1)\ndef run():\n    main()\nrun()\n", None),  # one entry point called is enough
    ("class A:\n    def main(self):\n        pass\n", None),
    ("def main(:\n", None),                                          # does not parse
])
def test_uncalled_entry_point(code, expected):
    assert uncalled_entry_point(code) == expected


def test_the_diagnosis_needs_exit_0_and_no_output():
    msg = silent_entry_point_diagnosis(UNCALLED, 0, "", "", "`codebase/step_2.py`")
    assert "`codebase/step_2.py` defines `main()`" in msg and 'if __name__ == "__main__":\n    main()' in msg
    assert silent_entry_point_diagnosis(UNCALLED, 0, "something\n", "", "x") is None
    assert silent_entry_point_diagnosis(UNCALLED, 0, "", "a warning\n", "x") is None
    assert silent_entry_point_diagnosis(UNCALLED, 1, "", "", "x") is None


class _Critic:
    calls = 0

    def with_structured_output(self, _schema):
        return self

    def invoke(self, msgs, config=None):
        _Critic.calls += 1
        return ExecutionVerdict(status="success")


def _state(tmp_path, code=UNCALLED, stdout=""):
    return {"step": Step(sub_task="s", sub_task_agent="engineer", bullet_points=["b"]), "step_number": 2,
            "attempts": 1, "work_dir": str(tmp_path), "current_code": EngineerResponse(python_code=code,
                                                                                      code_explanation="x"),
            "execution_stdout": stdout, "execution_stderr": "", "execution_returncode": 0,
            "execution_timed_out": False}


def test_the_code_gate_diagnoses_it_without_a_model_with_the_layer_on(tmp_path, monkeypatch):
    _Critic.calls = 0
    monkeypatch.setattr(sd_nodes, "_critic", lambda _c: _Critic())
    out = sd_nodes.execution_evaluator(_state(tmp_path), types.SimpleNamespace(
        context=PlanContext(main_task="t", workflow="staged")))
    v = out["current_execution_verdict"]
    assert v.status == "failure" and "defines `main()`" in v.error_summary and _Critic.calls == 0
    assert out["execution_verdict_modes"] == ["deterministic_entry_point"]


def test_the_code_gate_is_the_models_with_the_layer_off(tmp_path, monkeypatch):
    _Critic.calls = 0
    monkeypatch.setattr(sd_nodes, "_critic", lambda _c: _Critic())
    out = sd_nodes.execution_evaluator(_state(tmp_path), types.SimpleNamespace(context=PlanContext(main_task="t")))
    assert out["current_execution_verdict"].status == "success" and _Critic.calls == 1


def test_a_script_that_prints_is_judged_by_the_model(tmp_path, monkeypatch):
    _Critic.calls = 0
    monkeypatch.setattr(sd_nodes, "_critic", lambda _c: _Critic())
    sd_nodes.execution_evaluator(_state(tmp_path, stdout="result 1\n"), types.SimpleNamespace(
        context=PlanContext(main_task="t", workflow="staged")))
    assert _Critic.calls == 1


def test_the_loop_sends_the_model_back_with_the_diagnosis(tmp_path, monkeypatch):
    fixed = UNCALLED + "\nif __name__ == '__main__':\n    main()\n"
    replies = [call("write", path="codebase/step_1.py", content=UNCALLED),
               call("shell", command="python codebase/step_1.py"),
               AIMessage("done"),
               lambda msgs: call("write", path="codebase/step_1.py", content=fixed)
               if "defines `main()`" in str(msgs[-1].content) else AIMessage("not told"),
               call("shell", command="python codebase/step_1.py"),
               AIMessage("done")]
    model = Scripted(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    res = L.run_loop(ctx(), "SYSTEM", tmp_path, 1, 1)
    assert res["final_run_ok"] and res["stop"] == "done"
    first_run = [str(m.content) for m in model.seen[2] if m.type == "tool"][-1]
    assert "defines `main()`" in first_run          # the final run's own result says it
    assert "result 1" in [str(m.content) for m in model.seen[-1] if m.type == "tool"][-1]
