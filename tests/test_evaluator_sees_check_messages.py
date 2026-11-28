"""The step evaluator is shown what the deterministic checks told the engineer.

`step_feedback_history` holds only the evaluator's own feedback. When a no-model check
sent the engineer a message between two evaluator calls (`output_postcondition`
bouncing a clean run, `static_preflight` or `api_preflight` refusing a script), the
evaluator saw a script that had changed for a reason it had no record of.

Pinned down here, on the compiled graph with scripted models and the real executor:
  (1) each such message reaches the evaluator's prompt as one entry (check, attempt, one
      line, paths), in a section labelled as produced by code, with the instruction to
      name a check whose instruction contradicts the sub-task and to judge by the
      sub-task;
  (2) the record is "since the evaluator's last verdict": a verdict empties it, an
      evaluator error does not, and what the engine adds to a verdict (a settled
      conflict) is shown at the next one;
  (3) every length is bounded, the oldest entries are dropped first and counted;
  (4) with no such message there is no section, no placeholder and no state key.

No network.

Run:
    python -m pytest -q tests/test_evaluator_sees_check_messages.py
"""

import os
import sys
import textwrap
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Step
from cmbagent_lg.self_debug import check_messages as cm
from cmbagent_lg.self_debug import nodes as sd_nodes
from cmbagent_lg.self_debug.prompts import (
    render_deterministic_messages,
    step_evaluator_instructions,
)
from cmbagent_lg.self_debug.schemas import EngineerResponse, ExecutionVerdict, StepVerdict

SECTION = "----- MESSAGES FROM AUTOMATIC CHECKS --------"
LABEL = "PRODUCED BY CODE: not by you, and not by any reviewer."
INSTRUCTION = ("If an instruction listed here contradicts the sub-task as written, say so "
               "explicitly in `feedback` (name the check and the instruction) and judge the "
               "run by the sub-task, not by the check.")


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    monkeypatch.delenv("CMBAGENT_LG_API_PREFLIGHT", raising=False)
    for k in ("FILES", "DEPTH", "DIR_ENTRIES"):
        monkeypatch.delenv(f"CMBAGENT_LG_MANIFEST_MAX_{k}", raising=False)


def _step(sub_task, *bullets):
    return Step(sub_task=sub_task, sub_task_agent="engineer", bullet_points=list(bullets))


STEP = _step(
    "Compute the summary table for the second item.",
    "Save the summary to `data/b.json`.",
    "Do not overwrite or delete `data/a.json`.")
# Wording the post-run check misreads: both paths count as declared outputs.
MISREAD = _step(
    "Compute the summary table for the second item.",
    "Save `data/b.json` alongside `data/a.json`, which this step only reads.")

SILENT = """
    import json, os
    os.makedirs("data", exist_ok=True)
    json.dump({"ok": True}, open("data/b.json", "w"))
"""
ABSENT_NAME = """
    import json, os
    print(os.path.no_such_function_zz("data"))
"""
WRITES_NOTHING = """
    print("summary: 1.0 2.0")
"""
WRITE_OWN = """
    import json, os
    os.makedirs("data", exist_ok=True)
    json.dump({"item": "second", "values": [1.0, 2.0], "ok": True}, open("data/b.json", "w"))
    print("saved data/b.json; summary: 1.0 2.0")
"""
REWRITE_BOTH = """
    import json, os
    os.makedirs("data", exist_ok=True)
    for name in ("a", "b"):
        json.dump({"item": name, "ok": True, "again": True}, open(f"data/{name}.json", "w"))
        print("saved", f"data/{name}.json")
"""
LOAD_OWN = """
    import json
    print("data/b.json loaded, recomputation skipped:", json.load(open("data/b.json"))["ok"])
"""


def _seed(work_dir, *names):
    (work_dir / "data").mkdir(parents=True, exist_ok=True)
    for name in names:
        (work_dir / "data" / f"{name}.json").write_text('{"item": "%s", "ok": true}' % name)


def _graph_run(tmp_path, monkeypatch, step, codes, step_answers, max_n_attempts=8):
    """The compiled self_debug graph with scripted models. `codes[k]` is the engineer's
    k-th script (the last one repeats); `step_answers[k]` is the step evaluator's k-th
    answer, a `StepVerdict` or an exception to raise (the last one repeats). The code
    gate fails a run whose return code is not 0. Returns the final state and the
    prompts each model was given."""
    from cmbagent_lg.self_debug.graph import graph

    seen = types.SimpleNamespace(engineer=[], step=[])

    class _Proposer:
        def invoke(self, msgs, config=None):
            seen.engineer.append(msgs[0].content)
            k = min(len(seen.engineer), len(codes)) - 1
            return types.SimpleNamespace(text=textwrap.dedent(codes[k]))

    class _Formatter:
        def with_structured_output(self, _schema):
            return self

        def invoke(self, msgs, config=None):
            return EngineerResponse(python_code=msgs[1].content, code_explanation="x")

    class _Critic:
        schema = None

        def with_structured_output(self, schema):
            self.schema = schema
            return self

        def invoke(self, msgs, config=None):
            prompt = msgs[0].content
            if self.schema is ExecutionVerdict:
                if "\nreturncode: 0\n" in prompt:
                    return ExecutionVerdict(status="success")
                return ExecutionVerdict(status="failure", failure_kind="other",
                                        error_summary="the script did not run")
            seen.step.append(prompt)
            answer = step_answers[min(len(seen.step), len(step_answers)) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return answer

    critic = _Critic()
    monkeypatch.setattr(sd_nodes, "_proposer", lambda _c: _Proposer())
    monkeypatch.setattr(sd_nodes, "_formatter", lambda _c: _Formatter())
    monkeypatch.setattr(sd_nodes, "_critic", lambda _c: critic)
    ctx = PlanContext(main_task="t", enable_preflight=False, enable_intent_gate=False,
                      vlm_enabled=False, max_n_attempts=max_n_attempts)
    out = graph.invoke({"step": step, "step_number": 3, "work_dir": str(tmp_path)},
                       context=ctx)
    return out, seen


def _section(prompt):
    """The automatic-checks section of a step-evaluator prompt, or "" when absent."""
    if SECTION not in prompt:
        return ""
    return prompt.split(SECTION, 1)[1].split("----- CURRENT SUB-TASK", 1)[0]


REJECT = StepVerdict(fulfilled=False, unmet_requirements=["print the mean as well"],
                     feedback="Print the arithmetic mean of the values.")
PASS = StepVerdict(fulfilled=True)


# ── (1) the record reaches the evaluator's prompt ─────────────────────────────


def test_each_bounce_reaches_the_evaluator_prompt_labelled_as_code(tmp_path, monkeypatch):
    """Four attempts never reach the step evaluator: a script that never prints, one
    that uses a name the installed packages do not have, a clean run that wrote nothing,
    a clean run that rewrote the protected file. The fifth is judged, and the evaluator
    reads why the script changed four times."""
    _seed(tmp_path, "a")
    out, seen = _graph_run(
        tmp_path, monkeypatch, STEP,
        [SILENT, ABSENT_NAME, WRITES_NOTHING, REWRITE_BOTH, WRITE_OWN],
        [PASS])
    assert out["current_step_verdict"].fulfilled
    assert len(seen.step) == 1, "the first four attempts cost no step-evaluator call"
    prompt = seen.step[0]
    section = _section(prompt)
    assert section, prompt[-3000:]
    assert LABEL in " ".join(section.split())
    assert INSTRUCTION in " ".join(section.split())
    lines = [ln.strip() for ln in section.splitlines() if ln.strip().startswith("- attempt")]
    assert len(lines) == 4, lines
    # Which check, which attempt, one line, the paths.
    assert lines[0].startswith("- attempt 1, `static_preflight`: refused to run the script: "
                               "it never prints")
    assert lines[1].startswith("- attempt 2, `api_preflight`: did not run the script")
    assert "no_such_function_zz" in lines[1]
    assert lines[2].startswith("- attempt 3, `output_postcondition`: sent back a run that "
                               "exited 0: it did not write")
    assert lines[2].endswith("Paths: `data/b.json`.")
    assert lines[3].startswith("- attempt 4, `output_postcondition`: sent back a run that "
                               "exited 0: it modified or deleted")
    assert lines[3].endswith("Paths: `data/a.json`.")
    # The section sits between the evaluator's own feedback and the sub-task.
    assert prompt.index("YOUR PRIOR FEEDBACK ON THIS STEP") < prompt.index(SECTION)
    assert prompt.index(SECTION) < prompt.index("----- CURRENT SUB-TASK")
    assert "{deterministic_messages}" not in prompt and "{entries}" not in prompt


def test_the_api_preflight_bounce_keeps_the_attempt_number_of_the_script_it_refused(
        tmp_path, monkeypatch):
    """The refused script is attempt 1; the engineer's re-ask is attempt 2."""
    out, seen = _graph_run(tmp_path, monkeypatch, STEP, [ABSENT_NAME, WRITE_OWN], [PASS])
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 2
    section = _section(seen.step[0])
    assert "- attempt 1, `api_preflight`:" in section
    assert section.count("- attempt") == 1


# ── (2) since the evaluator's last verdict ────────────────────────────────────


def test_a_verdict_empties_the_record(tmp_path, monkeypatch):
    """Bounce, judged (rejected), judged again: the second prompt has the evaluator's
    own feedback and no automatic message, because none was sent after its verdict."""
    out, seen = _graph_run(
        tmp_path, monkeypatch, STEP, [WRITES_NOTHING, WRITE_OWN, WRITE_OWN], [REJECT, PASS])
    assert out["current_step_verdict"].fulfilled and len(seen.step) == 2
    assert "- attempt 1, `output_postcondition`:" in _section(seen.step[0])
    assert _section(seen.step[1]) == ""
    assert "attempt 2: unmet — print the mean as well" in seen.step[1]
    assert out["deterministic_messages"] == [] and out["deterministic_messages_dropped"] == 0


def test_a_bounce_after_a_verdict_is_shown_at_the_next_one_only(tmp_path, monkeypatch):
    _seed(tmp_path, "a")
    out, seen = _graph_run(
        tmp_path, monkeypatch, STEP, [WRITE_OWN, REWRITE_BOTH, WRITE_OWN], [REJECT, PASS])
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 3
    assert _section(seen.step[0]) == ""
    second = _section(seen.step[1])
    assert second.count("- attempt") == 1
    assert "- attempt 2, `output_postcondition`: sent back a run that exited 0: it modified " \
           "or deleted" in second


def test_an_evaluator_error_keeps_the_record_for_the_same_run(tmp_path, monkeypatch):
    """The model failed, the same run is judged again: no verdict was given in between,
    so the record is still there."""
    out, seen = _graph_run(
        tmp_path, monkeypatch, STEP, [WRITES_NOTHING, WRITE_OWN],
        [ValueError("an unusable answer"), PASS])
    assert out["current_step_verdict"].fulfilled and len(seen.step) == 2
    assert _section(seen.step[0]) and _section(seen.step[0]) == _section(seen.step[1])


def test_a_settled_conflict_is_reported_to_the_evaluator_at_its_next_verdict(
        tmp_path, monkeypatch):
    """The check bounced attempt 1 for not writing `data/a.json`; the evaluator rejected
    attempt 2 for writing it. Its next prompt says the check gave way."""
    _seed(tmp_path, "a")
    only_reads = StepVerdict(
        fulfilled=False,
        unmet_requirements=["`data/a.json` is only read by this step."],
        feedback="The second item's file is correct. The run also rewrote `data/a.json`, "
                 "which contradicts the sub-task: this step only reads it.")
    out, seen = _graph_run(
        tmp_path, monkeypatch, MISREAD, [WRITE_OWN, REWRITE_BOTH, LOAD_OWN],
        [only_reads, PASS])
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 3
    first, second = _section(seen.step[0]), _section(seen.step[1])
    # First verdict: it can see that a check, not it, asked for `data/a.json`.
    assert "- attempt 1, `output_postcondition`: sent back a run that exited 0: it did not " \
           "write" in first
    assert "`data/a.json`" in first
    # Second verdict: only what happened since, i.e. the arbitration of its own verdict.
    assert second.count("- attempt") == 1
    assert "- attempt 2, `output_postcondition`: your verdict on this attempt contradicted " \
           "this check's reading of the sub-task" in second
    assert "no longer requires 1 path(s) to be written" in second
    assert "Paths: `data/a.json`." in second


# ── (3) every length is bounded ───────────────────────────────────────────────


def test_an_entry_is_one_bounded_line():
    e = cm.entry("output_postcondition", 3, "word " * 400 + "\nsecond line",
                 [f"data/{'d' * 300}/file_{i}.json" for i in range(9)] + ["data/x.json"] * 3)
    assert "\n" not in e["reason"] and len(e["reason"]) <= cm.MAX_REASON
    assert e["reason"].endswith("...")
    assert len(e["paths"]) == cm.MAX_PATHS and e["more_paths"] == 10 - cm.MAX_PATHS
    assert all(len(p) <= cm.MAX_PATH and p.startswith("...") for p in e["paths"])
    line = cm.render_entries([e])
    assert line.count("\n") == 0 and len(line) < 760
    assert f"(and {10 - cm.MAX_PATHS} more)" in line


def test_state_keeps_the_newest_entries_and_counts_the_rest():
    state = {}
    for k in range(1, 31):
        state.update(cm.add(state, "static_preflight", k, f"refusal number {k}"))
    kept = state["deterministic_messages"]
    assert len(kept) == cm.MAX_KEPT
    assert [e["attempt"] for e in kept] == list(range(31 - cm.MAX_KEPT, 31))
    assert state["deterministic_messages_dropped"] == 30 - cm.MAX_KEPT


def test_the_rendering_drops_the_oldest_first_and_says_how_many():
    state = {}
    for k in range(1, 31):
        state.update(cm.add(state, "output_postcondition", k, f"message {k} " + "x" * 400,
                            [f"data/{'p' * 200}_{k}_{j}.json" for j in range(8)]))
    text = cm.render_for(state)
    lines = text.splitlines()
    shown = [ln for ln in lines if ln.startswith("  - attempt")]
    assert 1 <= len(shown) <= cm.MAX_SHOWN
    assert sum(len(ln) + 1 for ln in shown) <= cm.MAX_BLOCK
    # The newest is there, the oldest are not, and the first line counts them.
    assert shown[-1].startswith("  - attempt 30,")
    first_shown = int(shown[0].split("attempt ")[1].split(",")[0])
    assert first_shown == 30 - len(shown) + 1
    assert lines[0] == (f"  ({30 - len(shown)} earlier message(s) of these checks on this "
                        f"step are not shown.)")
    # The whole section of the prompt is bounded whatever the state holds.
    block = render_deterministic_messages(state["deterministic_messages"],
                                          state["deterministic_messages_dropped"])
    assert len(block) <= cm.MAX_BLOCK + 1400
    prompt = step_evaluator_instructions(
        PlanContext(main_task="t"), STEP, "out", [], [],
        deterministic_messages=state["deterministic_messages"],
        deterministic_messages_dropped=state["deterministic_messages_dropped"])
    assert block in prompt


def test_short_entries_are_all_shown_up_to_the_cap():
    entries = [cm.entry("api_preflight", k, f"message {k}") for k in range(1, cm.MAX_SHOWN + 3)]
    lines = cm.render_entries(entries).splitlines()
    assert lines[0] == "  (2 earlier message(s) of these checks on this step are not shown.)"
    assert len(lines) == cm.MAX_SHOWN + 1 and "message 3" in lines[1]


# ── (4) no bounce, no record ──────────────────────────────────────────────────


def test_no_record_when_no_check_spoke(tmp_path, monkeypatch):
    """Rejected by the evaluator, then accepted: neither prompt has the section, and the
    state never gets the keys."""
    out, seen = _graph_run(tmp_path, monkeypatch, STEP, [WRITE_OWN, WRITE_OWN], [REJECT, PASS])
    assert out["current_step_verdict"].fulfilled and len(seen.step) == 2
    for prompt in seen.step:
        assert SECTION not in prompt and "AUTOMATIC CHECKS" not in prompt
        assert "{deterministic_messages}" not in prompt
    assert "deterministic_messages" not in out and "deterministic_messages_dropped" not in out


def test_the_prompt_without_a_record_is_what_it_was():
    """An empty or absent record renders nothing, not even a blank line."""
    ctx = PlanContext(main_task="t")
    plain = step_evaluator_instructions(ctx, STEP, "out", [], ["attempt 1: goal not met"])
    for empty in (None, []):
        assert step_evaluator_instructions(
            ctx, STEP, "out", [], ["attempt 1: goal not met"],
            deterministic_messages=empty) == plain
    assert ("---------------------------------------------\n\n"
            "----- CURRENT SUB-TASK ----------------------") in plain
    assert render_deterministic_messages(None) == "" and render_deterministic_messages([]) == ""
    with_one = step_evaluator_instructions(
        ctx, STEP, "out", [], ["attempt 1: goal not met"],
        deterministic_messages=[cm.entry("static_preflight", 1, "refused to run the script")])
    assert with_one.replace(render_deterministic_messages(
        [cm.entry("static_preflight", 1, "refused to run the script")]), "") == plain


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
