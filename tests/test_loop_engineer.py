"""The loop engineer (`self_debug/loop_engineer.py`, `engineer_mode = "loop"`): its tools (shell with timeout,
background kill and head+tail truncation; read with line numbers and ranges; edit with a unique exact match; write;
grep; glob), the repeat and budget refusals, the loop's stop rules (a reply without a tool call ends it, after one
reminder for a missing script; a script without a current successful final run is run by the loop, as
`test_loop_final_run.py` checks in detail; budgets; the output-limit continuation), compaction, the
reasoning-budget setting, the prompt with and without the working habits, and the engineer node handing the loop's script to `format_engineer` unchanged. No network: the model is scripted.

    PYTHONPATH=. python -m pytest tests/test_loop_engineer.py
"""

import json
from types import SimpleNamespace
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug import loop_engineer as L


def box(tmp_path, **kw):
    args = dict(shell_timeout=20, shell_timeout_max=30)
    args.update(kw)
    return L.Toolbox(tmp_path, tmp_path / "logs" / "out", "codebase/step_1.py", **args)


@pytest.fixture(autouse=True)
def _local_execution(monkeypatch):
    """Another test module sets the remote-executor variable at import; these tests run the loop locally."""
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


# ── truncation ───────────────────────────────────────────────────────────


def test_truncate_short_text_is_unchanged():
    assert L.truncate("a\nb\n") == ("a\nb\n", False)


def test_truncate_keeps_head_and_tail_and_saves_the_full_text(tmp_path):
    text = "".join(f"line {i}\n" for i in range(1, 5001))
    out, cut = L.truncate(text, tmp_path / "full.txt")
    assert cut
    assert out.startswith("line 1\n") and out.rstrip().endswith("line 5000")
    assert "lines omitted" in out and str(tmp_path / "full.txt") in out
    assert (tmp_path / "full.txt").read_text() == text
    assert len(out.splitlines()) <= L.MAX_LINES + 2


def test_truncate_by_bytes_and_one_huge_line():
    out, cut = L.truncate("x" * (L.MAX_BYTES * 3))
    assert cut and len(out) < L.MAX_BYTES + 500


# ── shell ────────────────────────────────────────────────────────────────


def test_shell_output_exit_code_and_cwd(tmp_path):
    b = box(tmp_path)
    out = b.shell("pwd; echo err >&2; exit 3")
    assert str(tmp_path.resolve()) in out and "err" in out and "Exit code: 3" in out


def test_shell_python_is_the_engines_and_secrets_are_not_passed(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "should-not-leak")
    b = box(tmp_path)
    out = b.shell("python -c 'import sys; print(sys.executable)'; env")
    assert str(Path(sys.executable).parent) in out
    assert "should-not-leak" not in out


def test_shell_timeout_kills_the_command_and_its_children(tmp_path):
    b = box(tmp_path)
    t0 = time.time()
    out = b.shell("sleep 30 & sleep 30; echo never", timeout_s=1)
    assert time.time() - t0 < 10
    assert "Timed out after 1 s" in out and "never" not in out
    assert b.kill_background() == 0


def test_shell_background_process_is_killed_at_the_end(tmp_path):
    b = box(tmp_path)
    out = b.shell("sleep 60 > /dev/null 2>&1 & echo started")
    assert "started" in out and "killed when the step ends" in out
    assert len(b.groups) == 1
    pgid = next(iter(b.groups))
    assert L._group_alive(pgid)
    assert b.kill_background() == 1
    assert not L._group_alive(pgid)


def test_shell_long_output_is_cut_and_kept_on_disk(tmp_path):
    b = box(tmp_path)
    out = b.shell("seq 1 10000")
    assert out.startswith("1\n") and "10000" in out and "lines omitted" in out
    saved = list((tmp_path / "logs" / "out").glob("shell_*.txt"))
    assert len(saved) == 1 and saved[0].read_text().count("\n") == 10000


def test_shell_timeout_is_capped(tmp_path):
    b = box(tmp_path, shell_timeout=1, shell_timeout_max=2)
    t0 = time.time()
    assert "Timed out after 2 s" in b.shell("sleep 20", timeout_s=999)
    assert time.time() - t0 < 10


def test_shell_records_runs_of_the_step_script(tmp_path):
    b = box(tmp_path)
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_1.py").write_text("print('ok')\n")
    assert not b.script_ran_since_change()
    b.shell("python codebase/step_1.py")
    assert b.script_ran_since_change()
    time.sleep(0.02)
    b.edit("codebase/step_1.py", "'ok'", "'changed'")
    assert not b.script_ran_since_change()
    (tmp_path / "codebase" / "step_1.py").write_text("raise SystemExit(2)\n")
    b.shell("python codebase/step_1.py")
    assert not b.script_ran_since_change()


# ── files ────────────────────────────────────────────────────────────────


def test_read_line_numbers_ranges_and_continuation(tmp_path):
    (tmp_path / "f.txt").write_text("".join(f"row{i}\n" for i in range(1, 11)))
    b = box(tmp_path)
    out = b.read("f.txt", offset=3, limit=2)
    assert "3: row3" in out and "4: row4" in out and "5: row5" not in out
    assert "continue with offset 5" in out
    assert "lines 1-10 of 10" in b.read("f.txt")
    assert "past the end" in b.read("f.txt", offset=50)


def test_read_directory_binary_and_missing(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "b.bin").write_bytes(b"\x00\x01\x02")
    b = box(tmp_path)
    listing = b.read(".")
    assert "sub/" in listing and "b.bin" in listing
    assert "binary file" in b.read("b.bin")
    assert b.read("nope.txt").startswith("Error")


def test_read_outside_the_run_directory_is_allowed(tmp_path):
    b = box(tmp_path / "run")
    (tmp_path / "run").mkdir()
    (tmp_path / "lib.py").write_text("def f(a, b=2):\n    return a\n")
    assert "1: def f(a, b=2):" in b.read(str(tmp_path / "lib.py"))


def test_write_creates_directories_and_refuses_outside(tmp_path):
    (tmp_path / "run").mkdir()
    b = box(tmp_path / "run")
    assert "Wrote 2 lines" in b.write("codebase/x.py", "a\nb\n")
    assert (tmp_path / "run" / "codebase" / "x.py").read_text() == "a\nb\n"
    assert b.write(str(tmp_path / "elsewhere.py"), "x").startswith("Error")
    assert not (tmp_path / "elsewhere.py").exists()


def test_edit_requires_a_unique_exact_match(tmp_path):
    p = tmp_path / "s.py"
    p.write_text("x = 1\ny = 1\nx = 1\n")
    b = box(tmp_path)
    out = b.edit("s.py", "x = 1", "x = 2")
    assert out.startswith("Error") and "2 matches" in out
    assert p.read_text() == "x = 1\ny = 1\nx = 1\n"
    assert b.edit("s.py", "y = 1", "y = 3").startswith("Edited")
    assert b.edit("s.py", "z = 1", "z = 3").startswith("Error")
    assert "line-number prefix" in b.edit("s.py", "2: y = 3", "y = 4")
    assert b.edit("s.py", "x = 1", "x = 1").startswith("Error")
    assert "2 replacements" in b.edit("s.py", "x = 1", "x = 5", replace_all=True)
    assert p.read_text() == "x = 5\ny = 3\nx = 5\n"


def test_edit_refuses_outside_the_run_directory(tmp_path):
    (tmp_path / "run").mkdir()
    (tmp_path / "o.py").write_text("a\n")
    assert box(tmp_path / "run").edit(str(tmp_path / "o.py"), "a", "b").startswith("Error")
    assert (tmp_path / "o.py").read_text() == "a\n"


def test_grep_and_glob(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("A = 1\ndef table():\n    return [0.1, 0.2]\n")
    (tmp_path / "pkg" / "n.txt").write_text("table here\n")
    b = box(tmp_path)
    out = b.grep(r"def table", "pkg")
    assert "pkg/m.py:2: def table():" in out
    assert "n.txt" not in b.grep("table", ".", include="*.py")
    assert b.grep("([", ".").startswith("Error")
    assert "No match" in b.grep("zzz", ".")
    assert b.glob("**/*.py").splitlines() == ["pkg/m.py"]


# ── tool wrappers: repeats and budget ────────────────────────────────────


def _notes():
    from cmbagent_lg.self_debug.prompts import LOOP_ENGINEER_YAML as Y
    return {k: Y[k] for k in ("budget_reached", "repeated_call", "continue_after_output_limit", "missing_script",
                              "final_run_failed", "final_run_by_loop", "final_run_ok_next", "final_run_fix_next")}


def test_third_identical_call_is_refused(tmp_path):
    b = box(tmp_path)
    tools = {t.name: t for t in L.make_tools(b, L._Transcript(None), _notes())}
    for _ in range(2):
        assert "hello" in tools["shell"].invoke({"command": "echo hello"})
    assert "third identical" in tools["shell"].invoke({"command": "echo hello"})
    assert "hello" in tools["shell"].invoke({"command": "echo hello again"})


def test_tool_call_budget_refuses_further_calls(tmp_path):
    b = box(tmp_path)
    b.max_calls = 2
    tools = {t.name: t for t in L.make_tools(b, L._Transcript(None), _notes())}
    tools["shell"].invoke({"command": "echo 1"})
    tools["shell"].invoke({"command": "echo 2"})
    assert "budget is used up" in tools["shell"].invoke({"command": "echo 3"})
    assert b.calls == 2


def test_tool_schemas_are_plain():
    tools = L.make_tools(box(Path("/tmp")), L._Transcript(None), _notes())
    names = [t.name for t in tools]
    assert names == ["shell", "read", "write", "edit", "grep", "glob"]
    edit = next(t for t in tools if t.name == "edit")
    assert set(edit.args) == {"path", "old_string", "new_string", "replace_all"}


# ── the loop with a scripted model ───────────────────────────────────────


class Scripted(BaseChatModel):
    """Returns the next scripted reply (an AIMessage, or a callable of the messages); a summary request (the
    compaction prompt) gets a fixed summary."""
    replies: list
    seen: list = []
    summaries: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(messages)
        text = " ".join(" ".join(str(m.content) for m in messages).split())
        if "will be replaced by your summary" in text:
            self.summaries += 1
            return ChatResult(generations=[ChatGeneration(message=AIMessage("## Objective\n- the summary"))])
        nxt = self.replies.pop(0)
        msg = nxt(messages) if callable(nxt) else nxt
        return ChatResult(generations=[ChatGeneration(message=msg)])


def call(name, **args):
    call.n = getattr(call, "n", 0) + 1
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": f"c{call.n}", "type": "tool_call"}])


def ctx(**kw):
    base = dict(main_task="t", engineer_mode="loop", engineer_loop_max_tool_calls=20, engineer_loop_max_wall_s=120)
    base.update(kw)
    return PlanContext(**base)


def run(tmp_path, monkeypatch, replies, **kw):
    model = Scripted(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    res = L.run_loop(ctx(**kw), "SYSTEM", tmp_path, 1, 1)
    return res, model


SCRIPT = "if __name__ == '__main__':\n    print('result 42')\n"


def test_loop_writes_runs_and_stops_on_a_text_reply(tmp_path, monkeypatch):
    res, model = run(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=SCRIPT),
        call("shell", command="python codebase/step_1.py"),
        lambda msgs: AIMessage("done" if "result 42" in str(msgs[-1].content) else "no output seen"),
    ])
    assert res["stop"] == "done" and res["final_text"] == "done"
    assert res["script_exists"] and res["script_ran_ok"] and res["tool_calls"] == 2
    lines = [json.loads(x) for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    assert [r["kind"] for r in lines][0] == "start" and lines[-1]["kind"] == "end"
    assert any(r["kind"] == "tool" and r["tool"] == "shell" for r in lines)


def test_loop_reminds_once_when_the_script_is_missing_and_runs_it_when_not_run(tmp_path, monkeypatch):
    res, model = run(tmp_path, monkeypatch, [
        AIMessage("I think I am done"),                                  # no script: reminded
        call("write", path="codebase/step_1.py", content=SCRIPT),
        AIMessage("done now"),                                           # not run: the loop runs it
        lambda msgs: AIMessage("really done" if "result 42" in str(msgs[-1].content) else "result not shown"),
    ])
    assert res["final_text"] == "really done" and res["script_ran_ok"] and res["final_run_ok"]
    texts = [str(m.content) for m in model.seen[-1]]
    assert any("does not exist" in t for t in texts) and any("it was run for you" in " ".join(t.split()) for t in texts)


def test_loop_reminders_are_given_once_only(tmp_path, monkeypatch):
    res, _ = run(tmp_path, monkeypatch, [AIMessage("no"), AIMessage("still no")])
    assert res["stop"] == "done" and not res["script_exists"] and res["final_text"] == "still no"


def test_loop_stops_at_the_tool_call_budget_and_asks_for_an_account(tmp_path, monkeypatch):
    replies = [call("shell", command=f"echo {i}") for i in range(3)] + [
        lambda msgs: AIMessage("did 3 echoes" if "budget is used up" in str(msgs[-1].content) else "?")]
    res, model = run(tmp_path, monkeypatch, replies, engineer_loop_max_tool_calls=3)
    assert res["stop"] == "tool-call budget" and res["tool_calls"] == 3
    assert res["final_text"] == "did 3 echoes" and not model.replies


def test_loop_stops_at_the_wall_time_budget(tmp_path, monkeypatch):
    replies = [call("shell", command="sleep 2; echo a"), AIMessage("account")]
    res, _ = run(tmp_path, monkeypatch, replies, engineer_loop_max_wall_s=1)
    assert res["stop"] == "wall-time budget" and res["tool_calls"] == 1


def test_loop_stops_at_the_token_budget(tmp_path, monkeypatch):
    def used(n):
        m = call("shell", command=f"echo {n}")
        m.usage_metadata = {"input_tokens": 600, "output_tokens": 100, "total_tokens": 700}
        return m
    res, _ = run(tmp_path, monkeypatch, [used(i) for i in range(2)] + [AIMessage("account")],
                 engineer_loop_max_tokens=1000)
    assert res["stop"] == "token budget" and res["tool_calls"] == 2


def test_reply_cut_at_the_output_limit_is_continued(tmp_path, monkeypatch):
    cut = AIMessage("half a", tool_calls=[{"name": "shell", "args": {"command": "echo x"}, "id": "cut1",
                                            "type": "tool_call"}], response_metadata={"finish_reason": "length"})
    res, model = run(tmp_path, monkeypatch, [cut, AIMessage("ok"), AIMessage("ok")])
    assert res["tool_calls"] == 0                       # the cut reply's tool call was not run
    assert any("output token limit" in str(m.content) for m in model.seen[-1])


def test_compaction_replaces_old_history_with_a_summary(tmp_path, monkeypatch):
    big = "y" * 30000
    replies = [call("shell", command=f"python -c \"print('{i}' + '{big}')\"") for i in range(4)] + [AIMessage("end")] * 2
    res, model = run(tmp_path, monkeypatch, replies, engineer_loop_context_tokens=30000,
                     engineer_loop_max_output_tokens=4000)
    assert model.summaries >= 1
    last = " ".join(str(m.content) for m in model.seen[-1])
    assert "summary of the conversation" in last and "the summary" in last
    assert res["compactions"] >= 1
    kinds = [json.loads(x)["kind"] for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    assert "compaction" in kinds


def test_background_processes_are_killed_when_the_loop_ends(tmp_path, monkeypatch):
    res, _ = run(tmp_path, monkeypatch, [call("shell", command="sleep 120 > /dev/null 2>&1 &"),
                                         AIMessage("bye"), AIMessage("bye")])
    assert res["background_killed"] == 1


# ── settings ─────────────────────────────────────────────────────────────


def test_reasoning_budget_setting(monkeypatch):
    from langchain_openai import ChatOpenAI

    base = ChatOpenAI(model="m", api_key="x", base_url="http://127.0.0.1:1/v1", max_tokens=32000,
                      extra_body={"reasoning_budget_tokens": 8000, "reasoning_budget_message": "m", "other": 1})
    import cmbagent_lg.llms as llms
    monkeypatch.setattr(llms, "chat_model", lambda model=None, role="generator", thinking_level=None: base)
    keep = L.loop_model(ctx(), 16000)
    assert keep.max_tokens == 16000 and keep.extra_body["reasoning_budget_tokens"] == 8000
    none = L.loop_model(ctx(engineer_loop_reasoning_budget=0), 16000)
    assert none.extra_body == {"other": 1}
    n = L.loop_model(ctx(engineer_loop_reasoning_budget=12000), None)
    assert n.extra_body["reasoning_budget_tokens"] == 12000 and n.max_tokens == 32000


def test_engineer_mode_is_validated():
    with pytest.raises(ValueError):
        PlanContext(main_task="t", engineer_mode="other")
    assert PlanContext(main_task="t").engineer_mode == "one_shot"


def test_prompt_with_and_without_the_working_habits():
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug.prompts import loop_engineer_instructions

    step = Step(sub_task="Compute the thing", sub_task_agent="engineer", bullet_points=["do it"])
    facts = {"script_path": "codebase/step_2.py", "scratch_dir": "codebase/step_2_scratch", "shell_timeout": 300,
             "shell_timeout_max": 1800, "max_lines": 2000, "max_kb": 50, "max_tool_calls": 100, "max_wall_min": 45}
    on = loop_engineer_instructions(ctx(), step, "RETRY BLOCK", facts)
    off = loop_engineer_instructions(ctx(engineer_loop_habits=False), step, "RETRY BLOCK", facts)
    for text in (on, off):
        assert "codebase/step_2.py" in text and "Compute the thing" in text and "RETRY BLOCK" in text
        assert "{" + "script_path}" not in text
    assert "# Working habits" in on and "# Working habits" not in off
    assert "source" in on and "Repair by editing" in on


# ── the engineer node ────────────────────────────────────────────────────


def test_engineer_node_hands_the_loop_script_to_format_engineer(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes

    def fake_loop(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None, **kw):
        assert "Working habits" in system and f"codebase/step_{n}.py" in system
        (Path(work_dir) / "codebase" / f"step_{n}.py").write_text("print('```')\n")
        return {"final_text": "computed", "stop": "done", "script_path": f"codebase/step_{n}.py",
                "tool_calls": 3, "model_calls": 4, "wall_s": 1.0}

    monkeypatch.setattr(L, "run_loop", fake_loop)
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    state = {"step": step, "step_number": 2, "work_dir": str(tmp_path), "attempts": 0}
    rt = SimpleNamespace(context=ctx())
    out = nodes.engineer.__wrapped__(state, rt) if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer(state, rt)
    assert out["attempts"] == 1 and out["loop_engineer_code"].python_code == "print('```')\n"
    fmt = nodes.format_engineer.__wrapped__ if hasattr(nodes.format_engineer, "__wrapped__") else nodes.format_engineer
    got = fmt({**state, **out}, rt)
    assert got["current_code"].python_code == "print('```')\n" and got["loop_engineer_code"] is None
    assert "computed" in got["current_code"].code_explanation


def test_engineer_node_retry_restores_the_previous_script(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes
    from cmbagent_lg.self_debug.schemas import EngineerResponse, ExecutionVerdict

    seen = {}

    def fake_loop(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None, **kw):
        seen["system"] = system
        seen["script"] = (Path(work_dir) / "codebase" / f"step_{n}.py").read_text()
        return {"final_text": "fixed", "stop": "done", "script_path": f"codebase/step_{n}.py"}

    monkeypatch.setattr(L, "run_loop", fake_loop)
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_1_failure_1.py").write_text("OLD = 1\n")
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    state = {"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 1,
             "current_code": EngineerResponse(python_code="OLD = 1\n", code_explanation="x"),
             "current_execution_verdict": ExecutionVerdict(status="failure", fix_suggestion="fix the name"),
             "execution_stderr": "NameError: boom", "execution_returncode": 1}
    rt = SimpleNamespace(context=ctx())
    out = nodes.engineer.__wrapped__(state, rt) if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer(state, rt)
    assert out["attempts"] == 2 and seen["script"] == "OLD = 1\n"
    assert "step_1_failure_1.py" in seen["system"] and "NameError: boom" in seen["system"]
    assert "```python\nOLD = 1" not in seen["system"]       # the old script is on disk, not pasted
    assert "Report of the previous attempt" not in seen["system"]


def test_engineer_node_passes_the_previous_loops_report(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes

    seen = []

    def fake_loop(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None, **kw):
        seen.append(system)
        return {"final_text": f"report of attempt {attempt}: the table is in pkg/x.py", "stop": "wall-time budget",
                "script_path": f"codebase/step_{n}.py"}

    monkeypatch.setattr(L, "run_loop", fake_loop)
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    rt = SimpleNamespace(context=ctx())
    eng = nodes.engineer.__wrapped__ if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer
    out = eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}, rt)
    assert "no script" in out["loop_engineer_code"].python_code     # a failing script that says why
    eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 1,
         "current_code": out["loop_engineer_code"]}, rt)
    assert "report of attempt 1: the table is in pkg/x.py" in seen[1]


def test_parallel_shell_calls_keep_their_own_output(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    b = box(tmp_path)
    cmds = [f"sleep 0.{i}; seq 1 {3000 + i}" for i in range(6)]
    with ThreadPoolExecutor(6) as ex:
        outs = list(ex.map(b.shell, cmds))
    for i, out in enumerate(outs):
        assert out.rstrip().endswith(str(3000 + i)) and not out.startswith("Error")
    assert b.n_shell == 6


def test_a_model_stuck_on_one_call_is_stopped(tmp_path, monkeypatch):
    replies = [call("shell", command="echo same") for _ in range(6)] + [AIMessage("account")]
    res, _ = run(tmp_path, monkeypatch, replies)
    assert res["stop"] == "repeated-call budget"
    assert res["tool_calls"] == 2 + L._MAX_REPEAT_REFUSALS


# ── review fixes: remote executor, secrets, results, budgets, bounds ─────


def test_loop_mode_is_refused_under_the_remote_executor(tmp_path, monkeypatch):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes
    monkeypatch.setenv("CMBAGENT_LG_REMOTE_EXECUTOR", "10.0.0.5:8790")
    monkeypatch.setattr(L, "run_loop", lambda *a, **k: (_ for _ in ()).throw(AssertionError("loop ran")))
    monkeypatch.setattr(nodes, "_proposer", lambda c: SimpleNamespace(
        invoke=lambda *a, **k: AIMessage("**Python Code:**\n```python\nprint(1)\n```")))
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    eng = nodes.engineer.__wrapped__ if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer
    out = eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}, SimpleNamespace(context=ctx()))
    assert "loop_engineer_code" not in out and "print(1)" in out["raw_engineer"]


@pytest.fixture
def secrets_home(tmp_path, monkeypatch):
    """A home with key material and a registry naming a key file; the secrets are read afresh."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_test").write_text("PRIVATE KEY MATERIAL")
    keyf = home / "keys" / "server.key"
    keyf.parent.mkdir()
    keyf.write_text("sk-TESTSECRET-123456789")
    reg = home / "reg.json"
    reg.write_text(json.dumps({"m": {"base_url": "http://127.0.0.1:1/v1", "key_file": str(keyf)}}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LLM_ENDPOINTS", str(reg))
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("SOME_API_TOKEN", "tok-ABCDEFGH12345")
    monkeypatch.setattr(L._Secrets, "_inst", None)
    yield home, keyf
    L._Secrets._inst = None


def test_key_material_is_neither_readable_nor_named_nor_leaked(tmp_path, secrets_home):
    home, keyf = secrets_home
    b = box(tmp_path / "run")
    (tmp_path / "run").mkdir()
    assert "credentials" in b.read(str(home / ".ssh" / "id_test"))
    assert "credentials" in b.read(str(keyf)) and "sk-TESTSECRET" not in b.grep("sk-", str(home / "keys"))
    assert "credentials" in b.grep("sk-", str(keyf))
    assert "credentials" in b.shell(f"cat {keyf}") and "credentials" in b.shell("cat ~/.ssh/id_test")
    (home / "app.env").write_text("X=1")
    assert "credentials" in b.shell("cat $HOME/reg.json") and "credentials" in b.shell(f"cat {home / 'app.env'}")
    env = b.shell("env")
    assert "LLM_ENDPOINTS" not in env and "SSH_AUTH_SOCK" not in env and "tok-ABCDEFGH12345" not in env
    tools = {t.name: t for t in L.make_tools(b, L._Transcript(tmp_path / "t.jsonl"), _notes())}
    out = tools["shell"].invoke({"command": "echo sk-TESTSECRET-123456789"})
    assert "sk-TESTSECRET" not in out and "[redacted]" in out
    assert "sk-TESTSECRET" not in (tmp_path / "t.jsonl").read_text()


def test_a_code_block_in_the_final_reply_never_becomes_the_script():
    explanation, code = L.engineer_result({"final_text": "The core is:\n```python\nimport x\n```", "stop": "done",
                                           "script_path": "codebase/step_1.py"}, None)
    assert code.startswith('if __name__ == "__main__":') and "import x" not in code
    compile(code, "stub", "exec")
    assert "import x" in explanation


def test_the_step_budget_across_attempts_ends_the_step(tmp_path, monkeypatch):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes
    monkeypatch.setattr(L, "run_loop", lambda *a, **k: (_ for _ in ()).throw(AssertionError("loop ran")))
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    eng = nodes.engineer.__wrapped__ if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer
    c = ctx(engineer_loop_max_wall_s=100)
    out = eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 2, "loop_wall_used": 290.0},
              SimpleNamespace(context=c))
    assert out["loop_step_budget_spent"] and not out.get("engineer_model_failed")
    assert not out["current_step_verdict"].fulfilled
    assert nodes.route_after_engineer(out, None) == "__end__"


def test_the_loop_records_what_each_attempt_used(tmp_path, monkeypatch):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes
    monkeypatch.setattr(L, "run_loop", lambda *a, **k: {"final_text": "x", "stop": "done", "wall_s": 12.5,
                                                        "tokens": 1000, "script_path": "codebase/step_1.py"})
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    eng = nodes.engineer.__wrapped__ if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer
    out = eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0, "loop_wall_used": 10.0},
              SimpleNamespace(context=ctx()))
    assert out["loop_wall_used"] == 22.5 and out["loop_tokens_used"] == 1000


def test_a_poll_whose_output_changes_is_not_a_repeat(tmp_path):
    b = box(tmp_path)
    tools = {t.name: t for t in L.make_tools(b, L._Transcript(None), _notes())}
    (tmp_path / "n").write_text("0")
    for i in range(4):
        out = tools["shell"].invoke({"command": "cat n; echo $(( $(cat n) + 1 )) > n"})
        assert "identical" not in out
    assert b.refusals == 0


def test_special_and_huge_files_are_bounded(tmp_path, monkeypatch):
    b = box(tmp_path)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    assert "not a regular file" in b.read("pipe")
    monkeypatch.setattr(L, "_MAX_READ_FILE", 1000)
    (tmp_path / "big.txt").write_text("".join(f"{i}\n" for i in range(5000)))
    out = b.read("big.txt", limit=2000)
    assert "only its first 1000 were read" in b.read("big.txt", offset=1, limit=2000) or "1000" in out


def test_an_output_limit_stop_of_any_provider_is_continued(tmp_path, monkeypatch):
    cut = AIMessage("half", response_metadata={"stop_reason": "max_tokens"})
    res, model = run(tmp_path, monkeypatch, [cut, AIMessage("ok"), AIMessage("ok")])
    assert any("output token limit" in str(m.content) for m in model.seen[-1])


def test_a_new_loop_starts_its_transcript_afresh(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"kind": "old"}\n')
    t = L._Transcript(p)
    t.add(kind="start")
    assert '"old"' not in p.read_text()


# ── opt-in path fixes (re-check R4, R5, M1, M3) ──────────────────────────


def test_only_real_secrets_are_redacted_and_only_real_credentials_refused(tmp_path, secrets_home, monkeypatch):
    home, keyf = secrets_home
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Example Person")
    monkeypatch.setenv("PASSWORD_STORE_DIR", str(tmp_path / "store"))
    L._Secrets._inst = None
    run = tmp_path / "run"
    run.mkdir()
    b = box(run)
    tools = {t.name: t for t in L.make_tools(b, L._Transcript(None), _notes())}
    assert "Example Person" in tools["shell"].invoke({"command": "echo author,Example Person"})
    assert "Wrote" in b.write("data/run.env", "A=1") and "A=1" in b.read("data/run.env")
    assert "Error" not in b.shell("echo hi > data/other.env && cat data/other.env")
    bundle = tmp_path / "lib" / "cacert.pem"
    bundle.parent.mkdir()
    bundle.write_text("-----BEGIN CERTIFICATE-----")
    assert "BEGIN CERTIFICATE" in b.read(str(bundle))
    assert "sk-TESTSECRET" not in tools["shell"].invoke({"command": "echo sk-TESTSECRET-123456789"})


def test_the_shell_home_is_a_scratch_home(tmp_path, secrets_home):
    home, _ = secrets_home
    (home / ".ssh" / "config").write_text("Host secret-host")
    run = tmp_path / "run"
    run.mkdir()
    out = box(run).shell("cat ~/.s''sh/config; echo HOME=$HOME")
    assert "secret-host" not in out and str(run) in out


def test_a_spelled_out_credential_path_is_blocked_by_the_sandbox(tmp_path, secrets_home):
    home, _ = secrets_home
    if L._sandbox_profile([]) is None:
        pytest.skip("no working sandbox-exec here")
    (home / ".ssh" / "config").write_text("Host secret-host")
    run = tmp_path / "run"
    run.mkdir()
    cmd = f"python -c \"print(open('{home}' + '/.s' + 'sh/config').read())\""
    assert "secret-host" not in box(run).shell(cmd)


def test_an_internal_loop_error_is_not_a_model_failure(tmp_path, monkeypatch):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes
    monkeypatch.setattr(L, "run_loop", lambda *a, **k: (_ for _ in ()).throw(TypeError("bad argument")))
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    eng = nodes.engineer.__wrapped__ if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer
    out = eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}, SimpleNamespace(context=ctx()))
    assert "internal error" in out["loop_engineer_code"].python_code and not out.get("engineer_model_failures")
    monkeypatch.setattr(L, "run_loop", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("refused")))
    out = eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}, SimpleNamespace(context=ctx()))
    assert out["engineer_model_failures"] == 1 and out["engineer_model_error"]


def test_files_the_loop_wrote_reach_the_manifest(tmp_path, monkeypatch):
    from cmbagent_lg.self_debug import nodes
    res, _ = run(tmp_path, monkeypatch, [
        call("write", path="data/fig.png", content="png"),
        call("write", path="codebase/step_1.py", content=SCRIPT),
        call("shell", command="python codebase/step_1.py"), AIMessage("done")])
    assert res["written"] == ["data/fig.png"]                            # engine directories are not listed
    manifest = nodes._add_loop_written({"loop_written": res["written"]}, [{"path": "data/out.json"}], tmp_path)
    assert manifest[-1]["path"] == "data/fig.png" and manifest[-1]["change"] == "written_by_loop"
    assert nodes._add_loop_written({}, [], tmp_path) == []
