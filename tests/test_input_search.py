"""The bounded search before the missing-input gate (`self_debug/input_search.py`).

A script that opened a path that does not exist, while a file of that name sits under a
declared input root, used to end the step as UNFULFILLABLE ("absent from data/"). Now the
execution evaluator searches data/ and the input roots first: a hit is an ordinary failure
and the next engineer prompt lists the locations; only a file found nowhere keeps the
terminal missing-input route.

    PYTHONPATH=. python -m pytest tests/test_input_search.py
"""
import json
import os
import types
from pathlib import Path

import pytest
from langgraph.graph import END

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Step
from cmbagent_lg.self_debug import input_search as isr
from cmbagent_lg.self_debug import nodes
from cmbagent_lg.self_debug.schemas import EngineerResponse, ExecutionVerdict

STEP = Step(sub_task="Load the run's output list and tabulate the values", sub_task_agent="engineer",
            bullet_points=["Read output_list.txt for the run."])


def _rt(ctx):
    return types.SimpleNamespace(context=ctx)


def _fnf_state(wd: Path, path: str, attempts: int = 1, code: str = None) -> dict:
    code = code or f"import numpy as np\nz = np.loadtxt('{path}')\nprint(z)\n"
    return {
        "step": STEP, "step_number": 1, "work_dir": str(wd), "attempts": attempts,
        "current_code": EngineerResponse(python_code=code, code_explanation="t"),
        "execution_stderr": (f"Traceback (most recent call last):\n  File \"step_1.py\", line 2\n"
                             f"FileNotFoundError: [Errno 2] No such file or directory: '{path}'\n"),
        "execution_stdout": "", "execution_returncode": 1,
    }


def _verdict():
    return ExecutionVerdict(status="failure", failure_kind="other",
                            error_summary="FileNotFoundError: no such file", fix_suggestion="fix the path")


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """work_dir with an empty data/, and an input root holding <root>/<run>/output_list.txt."""
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    wd = tmp_path / "work"
    (wd / "data").mkdir(parents=True)
    root = tmp_path / "products"
    for run in ("run_a", "run_b"):
        (root / run / "series").mkdir(parents=True)
        (root / run / "output_list.txt").write_text("0.0\n0.5\n")
        (root / run / "series" / "out_0000.txt").write_text("1 2\n")
    return wd, root


def _evaluate(state, ctx, monkeypatch):
    """execution_evaluator with the model call replaced by a fixed failure verdict."""
    class _S:
        def invoke(self, *a, **k):
            return _verdict()

    class _M:
        def with_structured_output(self, *a, **k):
            return _S()
    monkeypatch.setattr(nodes, "_critic", lambda ctx: _M())
    out = nodes.execution_evaluator(state, _rt(ctx))
    return {**state, **out}


def test_same_basename_under_an_input_root_is_found_and_ranked(layout):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    wrong = str(root / "run_a" / "series" / "output_list.txt")
    rec = isr.search_missing_input(wrong, wd, ctx, attempt=1)
    assert rec["n_found"] == 2
    # the run the script named comes first
    assert rec["found"][0] == str(root / "run_a" / "output_list.txt")
    assert rec["truncated"] is None and isr.search_found(rec)
    assert rec["veto"] == "strong" and rec["n_strong"] == 1          # the other run is a weak hit


def test_wrong_path_is_an_ordinary_failure_with_the_locations_in_the_next_prompt(layout, monkeypatch, capsys):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)], max_n_attempts=3)
    wrong = str(root / "run_a" / "series" / "output_list.txt")
    state = _evaluate(_fnf_state(wd, wrong), ctx, monkeypatch)
    assert state["missing_input_search"]["found"]
    assert nodes._missing_provided_input(state, ctx) is None
    assert nodes.route_after_execution_evaluator(state, _rt(ctx)) == "engineer"
    err = capsys.readouterr().err
    assert "[input_search] step 1 attempt 1" in err and "NOT a missing input" in err
    logged = json.loads((wd / "logs" / "step_1_missing_input_search_1.json").read_text())
    assert logged["found"][0].endswith("run_a/output_list.txt")
    assert state["missing_input_searches"][0]["found"] is True
    note = nodes._input_search_note(state, attempts=2)
    assert "does NOT exist" in note and str(root / "run_a" / "output_list.txt") in note
    assert nodes._input_search_note(state, attempts=3) == ""          # stale after one attempt
    block = nodes.render_retry_context(
        attempts=2, max_attempts=3, last_code="x", last_stderr="e", last_stdout="", last_returncode=1,
        last_timed_out=False, last_fix_suggestion=None, error_history=["a"], input_search_note=note)
    assert block.index("WRONG INPUT PATH") < block.index("previous attempt's code")


def test_a_file_found_nowhere_keeps_the_missing_input_route(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    absent = str(root / "run_a" / "table_zzz.hdf5")
    state = _evaluate(_fnf_state(wd, absent), ctx, monkeypatch)
    rec = state["missing_input_search"]
    assert rec["found"] == [] and rec["close"] == []
    assert nodes.route_after_execution_evaluator(state, _rt(ctx)) == "missing_input"
    out = nodes.missing_input(state, _rt(ctx))
    assert out["unfulfillable"] is True
    assert "data/ and the declared input roots" in out["current_step_verdict"].feedback
    logged = json.loads((wd / "logs" / "step_1_missing_input.json").read_text())
    assert logged["search"]["basename"] == "table_zzz.hdf5"
    assert out["missing_input_record"]["missing"] == "table_zzz.hdf5"


def test_truncated_user_dir_is_found_by_basename(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    truncated = "/mnt/shared/users/someuser/project/run_b/output_list.txt"
    state = _evaluate(_fnf_state(wd, truncated), ctx, monkeypatch)
    assert state["missing_input_search"]["found"][0] == str(root / "run_b" / "output_list.txt")
    assert nodes.route_after_execution_evaluator(state, _rt(ctx)) == "engineer"


def test_close_name_in_the_existing_parent(layout):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    (root / "run_b" / "summary_table.hdf5").write_text("x")
    misspelt = str(root / "run_b" / "sumary_table.hdf5")
    rec = isr.search_missing_input(misspelt, wd, ctx, attempt=2)
    assert rec["found"] == []
    assert rec["close"] == [str(root / "run_b" / "summary_table.hdf5")]
    assert rec["veto"] == "close"
    assert "close name" in isr.render_search_note(rec)


@pytest.mark.parametrize("wanted, neighbour", [
    ("run_0077.hdf5", "run_0078.hdf5"),
    ("table_v0.5.txt", "table_v1.0.txt"),
    ("table_n1000_m1800.hdf5", "table_n1000_m3600.hdf5"),
    ("out_000.txt", "out_0000.txt"),
])
def test_a_close_name_with_other_numbers_is_a_hint_not_a_hit(layout, monkeypatch, wanted, neighbour):
    """The neighbouring frame, parameter value or resolution is a different input: the missing-input
    route stays, and the terminal note names the neighbour as not taken."""
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    (root / "run_b" / neighbour).write_text("x")
    path = str(root / "run_b" / wanted)
    state = _evaluate(_fnf_state(wd, path), ctx, monkeypatch)
    rec = state["missing_input_search"]
    assert rec["close"] == [] and rec["close_hint"] == [str(root / "run_b" / neighbour)]
    assert rec["veto"] is None and isr.render_search_note(rec) == ""
    assert nodes.route_after_execution_evaluator(state, _rt(ctx)) == "missing_input"
    fb = nodes.missing_input(state, _rt(ctx))["current_step_verdict"].feedback
    assert neighbour in fb and "not taken as this input" in fb


def test_a_same_name_file_under_another_run_vetoes_once(layout, monkeypatch):
    """A task naming a run that is not mirrored: output_list.txt exists under every OTHER run.
    The first attempt is retried with a do-not-substitute note; the second ends missing."""
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)], max_n_attempts=5)
    absent_run = str(root / "run_c" / "output_list.txt")
    s1 = _evaluate(_fnf_state(wd, absent_run, attempts=1), ctx, monkeypatch)
    rec = s1["missing_input_search"]
    assert rec["n_found"] == 2 and rec["strong"] == [] and rec["veto"] == "weak"
    assert nodes.route_after_execution_evaluator(s1, _rt(ctx)) == "engineer"
    note = nodes._input_search_note(s1, attempts=2)
    assert "only under directories the path did not name" in note
    assert "DIFFERENT input" in note and "report that the input is missing" in note
    s2 = _evaluate({**s1, **_fnf_state(wd, absent_run, attempts=2)}, ctx, monkeypatch)
    assert s2["missing_input_search"]["veto"] is None
    assert [b["veto"] for b in s2["missing_input_searches"]] == ["weak", None]
    assert nodes.route_after_execution_evaluator(s2, _rt(ctx)) == "missing_input"
    fb = nodes.missing_input(s2, _rt(ctx))["current_step_verdict"].feedback
    assert "exist only under directories the path did not name" in fb


def test_a_strong_hit_vetoes_on_every_attempt(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)], max_n_attempts=5)
    wrong = str(root / "run_a" / "series" / "output_list.txt")
    s1 = _evaluate(_fnf_state(wd, wrong, attempts=1), ctx, monkeypatch)
    s2 = _evaluate({**s1, **_fnf_state(wd, wrong, attempts=2)}, ctx, monkeypatch)
    assert [b["veto"] for b in s2["missing_input_searches"]] == ["strong", "strong"]
    assert nodes.route_after_execution_evaluator(s2, _rt(ctx)) == "engineer"


def test_a_directory_of_that_name_is_found(layout):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    rec = isr.search_missing_input(str(root / "series"), wd, ctx, attempt=1)
    assert rec["n_found"] == 2 and rec["veto"] == "weak"


def test_a_truncated_search_is_named_in_the_terminal_note(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    monkeypatch.setattr(isr, "MAX_ENTRIES", 2)
    absent = str(root / "run_a" / "table_zzz.hdf5")
    state = _evaluate(_fnf_state(wd, absent), ctx, monkeypatch)
    assert state["missing_input_search"]["truncated"] == "entries"
    fb = nodes.missing_input(state, _rt(ctx))["current_step_verdict"].feedback
    assert "stopped at its entries bound" in fb


def test_the_engineer_prompt_carries_the_wrong_path_note(layout, monkeypatch):
    """The wiring in `engineer()`: the attempt after a vetoing search opens with the note."""
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)], max_n_attempts=3, enable_api_digest=False)
    wrong = str(root / "run_a" / "series" / "output_list.txt")
    state = _evaluate(_fnf_state(wd, wrong), ctx, monkeypatch)
    seen = []

    class _P:
        def invoke(self, msgs, config=None):
            seen.append("\n".join(str(m.content) for m in msgs))
            return types.SimpleNamespace(text="```python\nprint(1)\n```")
    monkeypatch.setattr(nodes, "_proposer", lambda ctx: _P())
    nodes.engineer(state, _rt(ctx))
    assert "WRONG INPUT PATH" in seen[0]
    assert str(root / "run_a" / "output_list.txt") in seen[0]


def test_without_input_roots_data_is_still_searched(tmp_path, monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    wd = tmp_path / "w"
    (wd / "data" / "sub").mkdir(parents=True)
    (wd / "data" / "sub" / "cat.csv").write_text("a\n1\n")
    rec = isr.search_missing_input("data/cat.csv", wd, PlanContext(main_task="t"), attempt=1)
    assert rec["found"] == [str((wd / "data" / "sub" / "cat.csv").resolve())]


def test_symlink_loops_and_bounds(tmp_path, monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    root = tmp_path / "r"
    (root / "a").mkdir(parents=True)
    os.symlink(root, root / "a" / "loop")                  # a -> root -> a -> ...
    (root / "a" / "x.txt").write_text("1")
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    rec = isr.search_missing_input("/nowhere/x.txt", tmp_path / "w", ctx, attempt=1)
    assert rec["n_found"] == 1 and rec["truncated"] is None
    deep = root
    for i in range(5):
        deep = deep / f"d{i}"
    deep.mkdir(parents=True)
    (deep / "y.txt").write_text("1")
    shallow = isr.search_missing_input("/nowhere/y.txt", tmp_path / "w", ctx, limits={"depth": 2})
    assert shallow["n_found"] == 0
    capped = isr.search_missing_input("/nowhere/y.txt", tmp_path / "w", ctx, limits={"entries": 3})
    assert capped["truncated"] == "entries"


def test_a_stale_search_does_not_spare_a_later_attempt(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    absent = str(root / "nothing_like_it.dat")
    state = _fnf_state(wd, absent, attempts=2)
    state["current_execution_verdict"] = _verdict()
    state["missing_input_search"] = {"attempt": 1, "found": ["/somewhere/else.dat"], "close": []}
    assert not isr.found_elsewhere(state)
    assert nodes._missing_provided_input(state, ctx) == "nothing_like_it.dat"


def test_no_search_for_a_package_fault_or_a_created_file(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    path = str(wd / "data" / "output_list.txt")
    writes = f"open('{path}', 'w').write('1')\nimport numpy as np\nnp.loadtxt('{path}')\n"
    state = _evaluate(_fnf_state(wd, path, code=writes), ctx, monkeypatch)
    assert "missing_input_search" not in state


def test_remote_executor_skips_the_search(layout, monkeypatch):
    wd, root = layout
    monkeypatch.setenv("CMBAGENT_LG_REMOTE_EXECUTOR", "http://127.0.0.1:1")
    rec = isr.search_missing_input("/x/output_list.txt", wd, PlanContext(main_task="t", input_roots=[str(root)]))
    assert rec["skipped"] == "remote executor" and not isr.search_found(rec)


# ── a missing path inside the run's own working directory ─────────────────────────
#
# Measured: a script assembled its answer and validated it against `<work_dir>/<name>.schema.json`,
# which the task named but no step had written (the task gave the schema only in its text). The
# search found no such file, and the step ended as UNFULFILLABLE after one attempt ("MISSING
# input ... terminal not-fulfilled"), ending the run. Only the run writes in its working
# directory, so a path there (outside data/ and the input roots) is an ordinary failure.


def _with_earlier_outputs(wd):
    (wd / "data" / "values.npz").write_text("x")          # an earlier step's output
    (wd / "codebase").mkdir(exist_ok=True)


def test_a_missing_file_in_the_run_directory_is_an_ordinary_failure(layout, monkeypatch, capsys):
    wd, root = layout
    _with_earlier_outputs(wd)
    ctx = PlanContext(main_task="t", input_roots=[str(root)], max_n_attempts=3)
    absent = str(wd / "result.schema.json")
    state = _evaluate(_fnf_state(wd, absent), ctx, monkeypatch)
    rec = state["missing_input_search"]
    assert rec["found"] == [] and rec["close"] == [] and rec["veto"] == "run_dir"
    assert nodes._missing_provided_input(state, ctx) is None
    assert nodes.route_after_execution_evaluator(state, _rt(ctx)) == "engineer"
    err = capsys.readouterr().err
    assert "inside the run's working directory" in err and "NOT a missing input" in err
    assert "MISSING input" not in err
    note = nodes._input_search_note(state, attempts=2)
    assert "MISSING FILE IN THE RUN DIRECTORY" in note and absent in note
    assert "Do not invent input data" in note
    msgs = state["deterministic_messages"]
    assert msgs[-1]["check"] == "input_search" and "ordinary failure" in msgs[-1]["reason"]
    # Every attempt, not once per step: the next attempt failing the same way is retried too.
    state2 = _evaluate({**_fnf_state(wd, absent, attempts=2),
                        "missing_input_searches": state["missing_input_searches"]}, ctx, monkeypatch)
    assert state2["missing_input_search"]["veto"] == "run_dir"
    assert nodes.route_after_execution_evaluator(state2, _rt(ctx)) == "engineer"
    # At the attempt cap the step ends as an ordinary failure, not as unfulfillable.
    state3 = _evaluate(_fnf_state(wd, absent, attempts=3), ctx, monkeypatch)
    assert nodes.route_after_execution_evaluator(state3, _rt(ctx)) == END


def test_a_relative_path_and_a_subdirectory_of_the_run_directory_count_too(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    for path in ("result.schema.json", "checks/limits.json"):
        state = _evaluate(_fnf_state(wd, path), ctx, monkeypatch)
        assert state["missing_input_search"]["veto"] == "run_dir", path
        assert nodes.route_after_execution_evaluator(state, _rt(ctx)) != "missing_input"


def test_a_missing_file_under_data_or_outside_the_run_directory_stays_terminal(layout, monkeypatch):
    wd, root = layout
    ctx = PlanContext(main_task="t", input_roots=[str(root)])
    for absent in (str(wd / "data" / "table_zzz.csv"), "data/table_zzz.csv",
                   str(root / "run_a" / "table_zzz.hdf5"), str(wd.parent / "elsewhere" / "zzz.json")):
        state = _evaluate(_fnf_state(wd, absent), ctx, monkeypatch)
        assert state["missing_input_search"]["veto"] is None, absent
        assert nodes.route_after_execution_evaluator(state, _rt(ctx)) == "missing_input", absent
        assert nodes.missing_input(state, _rt(ctx))["unfulfillable"] is True


def test_in_run_dir(tmp_path):
    wd = tmp_path / "work"
    (wd / "data").mkdir(parents=True)
    inner_root = wd / "inputs"
    inner_root.mkdir()
    assert isr.in_run_dir(wd / "a.json", wd)
    assert isr.in_run_dir(wd / "sub" / "a.json", wd)
    assert not isr.in_run_dir(wd / "data" / "a.json", wd)
    assert not isr.in_run_dir(wd, wd)
    assert not isr.in_run_dir(tmp_path / "other" / "a.json", wd)
    # An input root inside the working directory is input data, not the run's own files.
    assert not isr.in_run_dir(inner_root / "a.json", wd, [inner_root])
    assert isr.in_run_dir(inner_root / "a.json", wd, [])
    # An input root that CONTAINS the working directory does not make the run's files inputs.
    assert isr.in_run_dir(wd / "a.json", wd, [tmp_path])
    # The working directory reached through a link.
    link = tmp_path / "link"
    os.symlink(wd, link)
    assert isr.in_run_dir(wd / "a.json", link) and isr.in_run_dir(link / "a.json", wd)
    assert not isr.in_run_dir(link / "data" / "a.json", wd)
