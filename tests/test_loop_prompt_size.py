"""The loop engineer's system prompt in loop mode: earlier steps' summaries without their executed code (the scripts
are on disk, their paths are given), only the most recent step's summary in full, the earlier steps' loop accounts
and the previous attempt's account capped with the path of the whole text. A one-shot step keeps the carryover of
before.

The case: a late step of a fleet run had a 68k-token loop prompt (three earlier steps' code and output in full,
18k characters of accounts), so `engineer_loop_compact_at_tokens` (90k) left the conversation 22k tokens; the loop
read its own 977-line script between compactions until its budget ran out three times. No network, no model.

    PYTHONPATH=. python -m pytest tests/test_loop_prompt_size.py
"""

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug import nodes as sd
from cmbagent_lg.self_debug.prompts import loop_engineer_instructions


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


CODE = "import numpy as np\n" + "\n".join(f"x{i} = {i}" for i in range(400))


def eng_block(n, out="value 1.5\n" + "row of output\n" * 300, not_delivered=False):
    lines = [f"### Step {n} (engineer): compute thing {n}", "", "**Executed code:**", "```python", CODE, "```", "",
             "**Execution output:**", out, ""]
    if not_delivered:
        lines += ["**NOT DELIVERED — judged infeasible in this environment:**", "", "- the second table", ""]
    return "\n".join(lines)


def res_block(n):
    return f"### Step {n} (researcher): write notes {n}\n\n**Written report (reports/step_{n}.md):**\n\n" + "w " * 3000


def test_without_code_replaces_the_code_by_the_scripts_path_and_keeps_the_output():
    out = dr._without_code(eng_block(3, out="the answer is 7"))
    assert "x399 = 399" not in out and "```python" not in out
    assert "`codebase/step_3.py`" in out and "`codebase/step_3.log`" in out
    assert "**Execution output:**\nthe answer is 7" in out
    assert dr._without_code(res_block(2)) == res_block(2)


def test_loop_rendering_keeps_only_the_most_recent_step_in_full_and_no_code():
    blocks = [res_block(1), eng_block(2, not_delivered=True), eng_block(3), eng_block(4, out="last output 9.25")]
    text = dr._render_previous_steps_for_loop(blocks, "**WORKSPACE FILE MANIFEST**\n- data/a.csv")
    assert "x399" not in text                       # no executed code at all
    assert "last output 9.25" in text               # the most recent step's output in full
    assert "value 1.5" not in text                  # earlier steps' outputs condensed
    assert "reports/step_1.md" in text and "codebase/step_2.py" in text and "codebase/step_3.log" in text
    assert "the second table" in text               # what an earlier step did not deliver is kept
    assert "WORKSPACE FILE MANIFEST" in text
    old = dr._render_previous_steps(blocks, "**WORKSPACE FILE MANIFEST**\n- data/a.csv", recent_full=3)
    assert len(text) < len(old) / 4


def test_loop_rendering_of_nothing_is_empty():
    assert dr._render_previous_steps_for_loop([], "") == ""


def _capture_run_step(monkeypatch, tmp_path, ctx, agent="engineer"):
    seen = {}

    def invoke(inp, context=None):
        seen.update(inp)
        return {"current_step_verdict": SimpleNamespace(fulfilled=True), "attempts": 1, "step_number": inp["step_number"]}

    monkeypatch.setattr(dr, "self_debug_graph", SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(dr, "researcher_graph", SimpleNamespace(invoke=invoke))
    plan = Plan(sub_tasks=[Step(sub_task="a", sub_task_agent="engineer", bullet_points=["x"]),
                           Step(sub_task="b", sub_task_agent="engineer", bullet_points=["y"]),
                           Step(sub_task="c", sub_task_agent=agent, bullet_points=["z"])])
    # A step in the middle of an invoke, not the first step of a resumed one (which would settle the review first).
    state = {"plan": plan, "step_index": 3, "work_dir": str(tmp_path), "step_summaries": [eng_block(1), eng_block(2)],
             "step_outcomes": [{"step_number": 1, "fulfilled": True}, {"step_number": 2, "fulfilled": True}],
             "resume_settled": True}
    dr.run_step(state, SimpleNamespace(context=ctx))
    return seen["previous_steps_execution_summary"]


def test_run_step_gives_a_loop_step_the_loop_rendering(monkeypatch, tmp_path):
    block = _capture_run_step(monkeypatch, tmp_path, PlanContext(main_task="t", engineer_mode="loop"))
    assert "x399" not in block and "codebase/step_2.py" in block


def test_run_step_keeps_the_carryover_of_before_for_a_one_shot_step(monkeypatch, tmp_path):
    block = _capture_run_step(monkeypatch, tmp_path, PlanContext(main_task="t"))
    assert block.count("x399 = 399") == 2           # both earlier steps' code, as before
    assert block.startswith(dr._render_previous_steps([eng_block(1), eng_block(2)], "", recent_full=3).rstrip())


def test_run_step_keeps_the_carryover_of_before_for_a_researcher_step_in_loop_mode(monkeypatch, tmp_path):
    block = _capture_run_step(monkeypatch, tmp_path, PlanContext(main_task="t", engineer_mode="loop"),
                              agent="researcher")
    assert block.count("x399 = 399") == 2


def test_accounts_are_capped_with_the_path_of_the_whole_account(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    for k in range(1, 7):
        (logs / f"step_{k}_loop_attempt_1_report.md").write_text(("line of account %d\n" % k) * 600)
    (logs / "step_5_loop_attempt_2_report.md").write_text("newer account of step 5\n" * 600)
    text = sd._previous_step_accounts(logs, 7)
    assert len(text) <= sd._ACCOUNTS_CHARS + 2000
    assert "account cut at" in text and "`logs/step_6_loop_attempt_1_report.md`" in text
    assert "newer account of step 5" in text and "line of account 5" not in text
    assert text.index("Step 1") < text.index("Step 6")      # step order
    assert "account not shown here (`logs/step_1_loop_attempt_1_report.md`)" in text


def test_cut_account_keeps_short_text_and_names_the_file_of_a_long_one():
    assert sd._cut_account("short", 100, "logs/x.md") == "short"
    out = sd._cut_account("a line\n" * 1000, 500, "logs/x.md")
    assert len(out) < 600 and out.endswith("the whole account is `logs/x.md`]")


def test_loop_prompt_lets_the_loop_read_earlier_reports_but_not_the_script():
    ctx = PlanContext(main_task="t", engineer_mode="loop")
    step = Step(sub_task="s", sub_task_agent="engineer", bullet_points=["b"])
    facts = {"script_path": "codebase/step_2.py", "scratch_dir": "codebase/step_2_scratch", "shell_timeout": 60,
             "shell_timeout_max": 120, "max_lines": 2000, "max_kb": 50, "max_tool_calls": 10, "max_wall_min": 5}
    text = loop_engineer_instructions(ctx, step, "", facts)
    assert "The script must not read `reports/` files" in text
    assert "You may read an earlier step's\n  report there" in text or "You may read an earlier step's" in text
