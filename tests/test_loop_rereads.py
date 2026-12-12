"""Repeated reads in the loop, and the step's script re-attached after a compaction.

A fleet loop read its own 977-line script page by page, was compacted every four or five calls, read it again, and
spent three attempts (18M tokens) without running it. Now: a page of a file read again with no change to it and no
command run since carries a note from its second re-read on, and a compaction attaches the step's script verbatim
when it fits (and forgets the pages read, so a read after it is not a repeat). No network: the model is scripted.

    PYTHONPATH=. python -m pytest tests/test_loop_rereads.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.self_debug import loop_engineer as L

from test_loop_compaction import Provider, comps, run as run_compacting, turn  # noqa: E402
from test_loop_engineer import box  # noqa: E402


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


NOTE = "its text is the same"


def _file(tmp_path, n=30):
    (tmp_path / "codebase").mkdir(exist_ok=True)
    p = tmp_path / "codebase" / "step_1.py"
    p.write_text("".join(f"x{i} = {i}\n" for i in range(n)))
    return p


def test_the_second_reread_of_a_page_gets_a_note(tmp_path):
    _file(tmp_path)
    b = box(tmp_path)
    assert NOTE not in b.read("codebase/step_1.py")
    assert NOTE not in b.read("codebase/step_1.py")         # first re-read
    out = b.read("codebase/step_1.py")                      # second re-read
    assert NOTE in out and "again 2 times" in out and b.reread_notes == 1
    assert out.startswith("File codebase/step_1.py, lines 1-30 of 30")     # the page itself is still given


def test_paging_through_a_file_is_not_a_repeat(tmp_path):
    _file(tmp_path, 100)
    b = box(tmp_path)
    for off in (1, 21, 41, 61, 81):
        assert NOTE not in b.read("codebase/step_1.py", offset=off, limit=20)


def test_an_edit_or_a_run_resets_the_count_and_a_viewer_does_not(tmp_path):
    _file(tmp_path)
    b = box(tmp_path)
    for _ in range(2):
        b.read("codebase/step_1.py")
    b.edit("codebase/step_1.py", "x0 = 0", "x0 = 10")
    assert NOTE not in b.read("codebase/step_1.py") + b.read("codebase/step_1.py")
    b.shell("python -c 'print(1)'")
    assert NOTE not in b.read("codebase/step_1.py") + b.read("codebase/step_1.py")
    b.shell("cat codebase/step_1.py > /dev/null")
    assert NOTE in b.read("codebase/step_1.py")


def test_rereads_of_another_file_are_counted_apart(tmp_path):
    _file(tmp_path)
    (tmp_path / "notes.txt").write_text("a\n")
    b = box(tmp_path)
    b.read("codebase/step_1.py")
    b.read("notes.txt")
    b.read("notes.txt")
    assert NOTE not in b.read("codebase/step_1.py")


def _script_turns(n_lines):
    code = "".join(f"value_{i} = {i} * 2\n" for i in range(n_lines)) + "if __name__ == '__main__':\n    print(1)\n"
    return [AIMessage("", tool_calls=[{"name": "write", "args": {"path": "codebase/step_1.py", "content": code},
                                       "id": "w1", "type": "tool_call"}])]


def test_a_compaction_attaches_the_steps_script(tmp_path, monkeypatch):
    replies = _script_turns(200) + [turn(i, 12000) for i in range(10)] + [AIMessage("done")] * 3
    res, model, events = run_compacting(tmp_path, monkeypatch, replies)
    c = comps(events, "summarised")
    assert c and all(e["script"].startswith("attached") for e in c), [e.get("script") for e in c]
    last = model.seen[-1]
    attached = [m for m in last if m.type == "human" and "as it is on disk now" in str(m.content)]
    assert attached and "value_199 = 199 * 2" in str(attached[-1].content)
    assert res["reread_notes"] == 0


def test_a_script_too_large_for_the_room_is_not_attached(tmp_path, monkeypatch):
    replies = _script_turns(6000) + [turn(i, 12000) for i in range(10)] + [AIMessage("done")] * 3
    res, model, events = run_compacting(tmp_path, monkeypatch, replies)
    c = comps(events, "summarised")
    assert c and all(e["script"].startswith("does not fit") for e in c)
    assert not any("as it is on disk now" in str(m.content) for m in model.seen[-1])


def test_without_a_script_the_compaction_says_so(tmp_path, monkeypatch):
    replies = [turn(i, 12000) for i in range(10)] + [AIMessage("done")] * 3
    res, model, events = run_compacting(tmp_path, monkeypatch, replies)
    c = comps(events, "summarised")
    assert c and all(e["script"] == "no script yet" for e in c)


def test_a_compaction_forgets_the_pages_read(tmp_path):
    _file(tmp_path)
    b = box(tmp_path)
    for _ in range(2):
        b.read("codebase/step_1.py")
    b.forget_reads()
    assert NOTE not in b.read("codebase/step_1.py") + b.read("codebase/step_1.py")
