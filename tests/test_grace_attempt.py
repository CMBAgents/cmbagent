"""One grace attempt when a conflict is settled on the last attempt.

`output_postcondition` (a pattern match on the sub-task text) and the step evaluator (a
model reading it) can give the engineer opposite instructions about a file. The
arbitration settles it in the evaluator's favour and tells the engineer; a bounce for a
changed protected file names the file to leave alone. When either happens on the last
attempt `max_n_attempts` allows, the step used to end before the engineer could act on
what it had just been told.

Pinned down here, on the compiled graph with scripted models and the real executor:
  (1) a conflict first seen at the cap gets one more attempt, numbered cap + 1, and the
      step passes; the same for a waiver with no earlier bounce and for a protected-file
      bounce at the cap;
  (2) with no conflict the cap is unchanged: an ordinary rejection, a crash, a bounce
      for a declared output that was not written, and a conflict settled before the cap
      all end where they did;
  (3) never two: the grace attempt is the last whatever happens on it;
  (4) the attempt number is its own everywhere (script and verdict file names, the step
      history's tags, the retry prompt), the routers and the pre-flight read the raised
      cap, and `deep_research` records `grace_attempt: true` with the reason, counts
      cap + 1 attempts and still treats the step as having spent its budget.

No network.

Run:
    python -m pytest -q tests/test_grace_attempt.py
"""

import json
import os
import sys
import textwrap
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langgraph.graph import END

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr_nodes
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug import nodes as sd_nodes
from cmbagent_lg.self_debug.api_preflight import api_preflight
from cmbagent_lg.self_debug.attempt_budget import (
    attempt_cap,
    grace_note,
    grant_grace_attempt,
    outcome_fields,
)
from cmbagent_lg.self_debug.output_postcondition import route_after_output_postcondition
from cmbagent_lg.self_debug.prompts import render_retry_context
from cmbagent_lg.self_debug.schemas import EngineerResponse, ExecutionVerdict, StepVerdict
from cmbagent_lg.vlm.reviewer import route_after_image_reviewer


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    monkeypatch.delenv("CMBAGENT_LG_API_PREFLIGHT", raising=False)
    for k in ("FILES", "DEPTH", "DIR_ENTRIES"):
        monkeypatch.delenv(f"CMBAGENT_LG_MANIFEST_MAX_{k}", raising=False)


def _rt(ctx):
    return types.SimpleNamespace(context=ctx)


def _step(sub_task, *bullets):
    return Step(sub_task=sub_task, sub_task_agent="engineer", bullet_points=list(bullets))


# `data/b.json` is declared, `data/a.json` protected.
STEP = _step(
    "Compute the summary table for the second item.",
    "Save the summary to `data/b.json`.",
    "Do not overwrite or delete `data/a.json`.")
# Wording the post-run check misreads: both paths count as declared outputs.
MISREAD = _step(
    "Compute the summary table for the second item.",
    "Save `data/b.json` alongside `data/a.json`, which this step only reads.")
ONLY_READS = StepVerdict(
    fulfilled=False,
    unmet_requirements=["`data/a.json` is only read by this step."],
    feedback="The second item's file is correct. The run also rewrote `data/a.json`, "
             "which contradicts the sub-task: this step only reads it.")
REJECT = StepVerdict(fulfilled=False, unmet_requirements=["print the mean as well"],
                     feedback="Print the arithmetic mean of the values.")
PASS = StepVerdict(fulfilled=True)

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
CRASH = """
    print("starting")
    raise RuntimeError("the computation failed")
"""


def _seed(work_dir, *names):
    (work_dir / "data").mkdir(parents=True, exist_ok=True)
    for name in names:
        (work_dir / "data" / f"{name}.json").write_text('{"item": "%s", "ok": true}' % name)


def _script_models(monkeypatch, codes, step_answers):
    """Scripted models for the self_debug graph: `codes[k]` is the engineer's k-th
    script and `step_answers[k]` the step evaluator's k-th verdict (the last of each
    repeats); the code gate fails a run whose return code is not 0. Returns the prompts
    each model was given and the number of scripts executed."""
    seen = types.SimpleNamespace(engineer=[], step=[], runs=0)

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
                                        error_summary="the script raised an exception")
            seen.step.append(prompt)
            return step_answers[min(len(seen.step), len(step_answers)) - 1]

    critic = _Critic()
    monkeypatch.setattr(sd_nodes, "_proposer", lambda _c: _Proposer())
    monkeypatch.setattr(sd_nodes, "_formatter", lambda _c: _Formatter())
    monkeypatch.setattr(sd_nodes, "_critic", lambda _c: critic)
    real_popen = sd_nodes.subprocess.Popen

    def _counting_popen(*a, **k):
        seen.runs += 1
        return real_popen(*a, **k)

    monkeypatch.setattr(sd_nodes.subprocess, "Popen", _counting_popen)
    return seen


def _ctx(cap):
    return PlanContext(main_task="t", enable_preflight=False, enable_intent_gate=False,
                       vlm_enabled=False, max_n_attempts=cap)


def _graph_run(tmp_path, monkeypatch, step, codes, step_answers, cap):
    from cmbagent_lg.self_debug.graph import graph

    seen = _script_models(monkeypatch, codes, step_answers)
    out = graph.invoke({"step": step, "step_number": 3, "work_dir": str(tmp_path)},
                       context=_ctx(cap))
    return out, seen


# ── (1) a conflict settled at the cap gets one more attempt ───────────────────


def test_a_conflict_first_seen_at_the_cap_gets_one_more_attempt_and_passes(
        tmp_path, monkeypatch, capsys):
    """cap = 2. Attempt 1 is bounced for not writing `data/a.json`; attempt 2 obeys and
    the step evaluator rejects it for writing that file. The arbitration settles it on
    the last allowed attempt, so attempt 3 exists, follows the evaluator and passes."""
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, MISREAD,
                           [WRITE_OWN, REWRITE_BOTH, LOAD_OWN], [ONLY_READS, PASS], cap=2)
    assert out["current_step_verdict"].fulfilled
    assert out["attempts"] == 3 and seen.runs == 3 and len(seen.engineer) == 3
    grace = out["grace_attempt"]
    assert (grace["granted_after_attempt"], grace["attempt"]) == (2, 3)
    assert grace["source"] == "step_evaluator_conflict"
    assert "`data/a.json`" in grace["reason"] and "attempt 2, the last one allowed" in grace["reason"]
    # The engineer is told that the attempt is extra, why, and which instruction stands.
    third = seen.engineer[2]
    assert "**Attempt 3 of 3 (1 remaining).**" in third
    assert "LAST CHANCE" in third
    assert "This is one extra attempt beyond the usual 2, granted once because" in third
    assert "No further attempt follows." in third
    assert "The step evaluator's reading stands" in third
    assert "extra attempt" not in seen.engineer[1]
    # Logged, and on disk.
    assert "[grace_attempt] step 3: attempt 2 was the last of 2" in capsys.readouterr().err
    record = json.loads((tmp_path / "logs" / "step_3_grace_attempt.json").read_text())
    assert record["attempt"] == 3 and record["reason"] == grace["reason"]


def test_without_the_grant_the_same_step_ends_at_the_cap(tmp_path, monkeypatch):
    """The same scripts and verdicts with the grant switched off: the step ends
    unfulfilled at attempt 2, having just been told which instruction stands."""
    monkeypatch.setattr(sd_nodes, "grant_grace_attempt", lambda *a, **k: {})
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, MISREAD,
                           [WRITE_OWN, REWRITE_BOTH, LOAD_OWN], [ONLY_READS, PASS], cap=2)
    assert not out["current_step_verdict"].fulfilled
    assert out["attempts"] == 2 and seen.runs == 2 and "grace_attempt" not in out
    assert out["output_conflict_note"]                      # settled, with nobody left to read it


def test_a_waiver_with_no_earlier_bounce_at_the_cap_gets_one_more_attempt(tmp_path, monkeypatch):
    """cap = 1. The only attempt wrote both files, so nothing was bounced; the evaluator
    objects to `data/a.json` being written and the check drops it. One more attempt."""
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, MISREAD, [REWRITE_BOTH, LOAD_OWN],
                           [ONLY_READS, PASS], cap=1)
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 2 and seen.runs == 2
    assert out["output_postcondition_waived"]["declared"] == ["data/a.json"]
    assert not out.get("output_conflict_note") and not out.get("output_postcondition_bounces")
    assert out["grace_attempt"]["source"] == "step_evaluator_conflict"
    assert "**Attempt 2 of 2 (1 remaining).**" in seen.engineer[1]


def test_a_protected_file_bounce_at_the_cap_gets_one_more_attempt(tmp_path, monkeypatch, capsys):
    """cap = 2. Attempt 2 rewrites the protected file and is sent back with the file and
    the protecting sentence named; attempt 3 leaves it alone and passes. No model judged
    attempt 2."""
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, STEP,
                           [WRITES_NOTHING, REWRITE_BOTH, LOAD_OWN], [PASS], cap=2)
    assert out["current_step_verdict"].fulfilled
    assert out["attempts"] == 3 and seen.runs == 3 and len(seen.step) == 1
    grace = out["grace_attempt"]
    assert grace["source"] == "protected_file_bounce" and grace["attempt"] == 3
    assert "sent attempt 2, the last one allowed, back for changing `data/a.json`" in grace["reason"]
    third = seen.engineer[2]
    assert "`data/a.json` was modified by this run" in third
    assert "This is one extra attempt beyond the usual 2" in third
    assert "[grace_attempt] step 3: attempt 2 was the last of 2" in capsys.readouterr().err


# ── (2) no conflict: the cap is unchanged ─────────────────────────────────────


@pytest.mark.parametrize("step, codes, answers, steps_judged", [
    # an ordinary rejection on every attempt
    (STEP, [WRITE_OWN], [REJECT], 2),
    # a crash on every attempt
    (STEP, [CRASH], [PASS], 0),
    # a declared output not written, at the cap: a bounce, but not a conflict
    (STEP, [WRITES_NOTHING], [PASS], 0),
], ids=["rejected", "crashed", "declared-output-not-written"])
def test_with_no_conflict_the_cap_is_unchanged(tmp_path, monkeypatch, step, codes, answers,
                                               steps_judged):
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, step, codes, answers, cap=2)
    assert out["attempts"] == 2 and seen.runs == 2 and len(seen.engineer) == 2
    assert len(seen.step) == steps_judged
    assert "grace_attempt" not in out
    assert not (tmp_path / "logs" / "step_3_grace_attempt.json").exists()
    assert not getattr(out.get("current_step_verdict"), "fulfilled", False)
    assert "extra attempt" not in "".join(seen.engineer)


def test_a_conflict_settled_before_the_cap_adds_nothing(tmp_path, monkeypatch):
    """cap = 3. The conflict is settled on attempt 2, so the engineer has attempt 3 to
    act on it; a rejection there for another reason ends the step at 3."""
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, MISREAD,
                           [WRITE_OWN, REWRITE_BOTH, LOAD_OWN], [ONLY_READS, REJECT], cap=3)
    assert not out["current_step_verdict"].fulfilled
    assert out["attempts"] == 3 and seen.runs == 3
    assert out["output_postcondition_waived"]["declared"] == ["data/a.json"]
    assert "grace_attempt" not in out
    assert "**Attempt 3 of 3 (1 remaining).**" in seen.engineer[2]
    assert "extra attempt" not in seen.engineer[2]


def test_a_passing_step_is_untouched(tmp_path, monkeypatch):
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, STEP, [WRITE_OWN], [PASS], cap=2)
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 1
    assert "grace_attempt" not in out


# ── (3) never two ─────────────────────────────────────────────────────────────


def test_a_second_protected_file_bounce_on_the_grace_attempt_ends_the_step(
        tmp_path, monkeypatch, capsys):
    """cap = 2. Attempt 2 and the grace attempt both rewrite the protected file: the
    step ends at 3 attempts."""
    _seed(tmp_path, "a")
    out, seen = _graph_run(tmp_path, monkeypatch, STEP, [WRITES_NOTHING, REWRITE_BOTH],
                           [PASS], cap=2)
    assert out["attempts"] == 3 and seen.runs == 3 and len(seen.engineer) == 3
    assert len(seen.step) == 0
    assert out["output_postcondition_rejected"] == "protected_modified"
    assert out["grace_attempt"]["granted_after_attempt"] == 2
    assert [b["attempt"] for b in out["output_postcondition_bounces"]] == [1, 2, 3]
    assert capsys.readouterr().err.count("[grace_attempt]") == 1


def test_a_second_conflict_on_the_grace_attempt_ends_the_step(tmp_path, monkeypatch):
    """cap = 2. The protected-file bounce at the cap grants the grace attempt; on it the
    evaluator and the check disagree about another matter. Settled, and the step ends."""
    _seed(tmp_path, "a")
    wants_a = StepVerdict(
        fulfilled=False, unmet_requirements=["`data/a.json` must be regenerated."],
        feedback="`data/a.json` was not updated by this run.")
    out, seen = _graph_run(tmp_path, monkeypatch, STEP,
                           [WRITES_NOTHING, REWRITE_BOTH, WRITE_OWN], [wants_a], cap=2)
    assert not out["current_step_verdict"].fulfilled
    assert out["attempts"] == 3 and seen.runs == 3 and len(seen.step) == 1
    assert out["output_postcondition_waived"]["protected"] == ["data/a.json"]
    assert out["grace_attempt"]["source"] == "protected_file_bounce"       # the first, only


def test_the_grant_is_refused_off_the_cap_and_after_a_first_grant(tmp_path):
    ctx = _ctx(4)
    for attempts in (0, 1, 3, 5, 6):
        assert grant_grace_attempt({"attempts": attempts}, ctx, "s", "r") == {}
    first = grant_grace_attempt({"attempts": 4, "step_number": 2, "work_dir": str(tmp_path)},
                                ctx, "step_evaluator_conflict", "the  reason\n here")
    rec = first["grace_attempt"]
    assert (rec["granted_after_attempt"], rec["attempt"], rec["reason"]) == (4, 5, "the reason here")
    assert json.loads((tmp_path / "logs" / "step_2_grace_attempt.json").read_text())["attempt"] == 5
    for attempts in (4, 5):
        assert grant_grace_attempt({"attempts": attempts, **first}, ctx, "s", "r") == {}
    # A context or a state it cannot read grants nothing and does not raise.
    assert grant_grace_attempt(None, ctx, "s", "r") == {}
    assert grant_grace_attempt({"attempts": "x"}, ctx, "s", "r") == {}


# ── (4) its own attempt number, the same cap everywhere ───────────────────────


def test_the_grace_attempt_has_its_own_number_on_disk_and_in_the_history(tmp_path, monkeypatch):
    """cap = 2, three failed attempts: each has its own script and log, the grace
    attempt's verdict has its own file, and the step history tags its write with 3."""
    _seed(tmp_path, "a")
    out, _seen = _graph_run(tmp_path, monkeypatch, MISREAD,
                            [WRITE_OWN, REWRITE_BOTH, WRITE_OWN], [ONLY_READS, REJECT], cap=2)
    assert not out["current_step_verdict"].fulfilled and out["attempts"] == 3
    codebase, logs = tmp_path / "codebase", tmp_path / "logs"
    for k in (1, 2, 3):
        assert (codebase / f"step_3_failure_{k}.py").exists(), k
        assert (codebase / f"step_3_failure_{k}.log").exists(), k
    assert not (codebase / "step_3.py").exists()
    assert (logs / "step_3_verdict_failure_2.json").exists()
    assert (logs / "step_3_verdict_failure_3.json").exists()
    assert json.loads((logs / "step_3_data_manifest.json").read_text())["attempt"] == 3
    # writes: path -> [run of the step, attempt, signature, exited 0]
    writes = json.loads((logs / "step_3_history.json").read_text())["writes"]
    assert writes["data/b.json"][:2] == [1, 3] and writes["data/b.json"][3] is True
    assert writes["data/a.json"][:2] == [1, 2]


def test_the_cap_every_router_reads():
    ctx = _ctx(4)
    granted = {"grace_attempt": {"attempt": 5, "reason": "r"}}
    assert attempt_cap({}, ctx) == 4 and attempt_cap(None, ctx) == 4
    assert attempt_cap(granted, ctx) == 5
    assert attempt_cap({"grace_attempt": True}, ctx) == 4            # only a record raises it
    rejected = StepVerdict(fulfilled=False, feedback="no")
    failed = ExecutionVerdict(status="failure", failure_kind="other", error_summary="x")
    for state, at_4, at_5 in (({}, END, END), (granted, "engineer", END)):
        for attempts, want in ((3, "engineer"), (4, at_4), (5, at_5)):
            st = {**state, "attempts": attempts}
            assert sd_nodes.route_after_step_evaluator(
                {**st, "current_step_verdict": rejected}, _rt(ctx)) == want
            assert sd_nodes.route_after_execution_evaluator(
                {**st, "current_execution_verdict": failed}, _rt(ctx)) == want
            assert route_after_output_postcondition(
                {**st, "output_postcondition_rejected": "missing_output"}, _rt(ctx)) == want
    # The image reviewer sends a revision back only while an attempt is left.
    review = types.SimpleNamespace(needs_revision=True)
    vlm = PlanContext(main_task="t", max_n_attempts=4, max_vlm_review_attempts=9)
    for state, attempts, want in (({}, 3, "engineer"), ({}, 4, "step_evaluator"),
                                  (granted, 4, "engineer"), (granted, 5, "step_evaluator")):
        assert route_after_image_reviewer(
            {**state, "attempts": attempts, "current_image_review": review}, _rt(vlm)) == want


def test_the_pre_flight_treats_the_grace_attempt_as_the_last(tmp_path):
    """A script the API pre-flight refuses on the last attempt is re-asked once without
    using an attempt. With the grace attempt granted, attempt cap is no longer the last
    one, and attempt cap + 1 is."""
    ctx = _ctx(2)
    code = EngineerResponse(python_code="import os\nprint(os.path.no_such_function_zz('x'))\n",
                            code_explanation="x")
    base = {"step": STEP, "step_number": 3, "work_dir": str(tmp_path), "current_code": code}
    granted = {"grace_attempt": {"attempt": 3, "reason": "r"}}
    assert api_preflight({**base, "attempts": 2}, _rt(ctx)).get("api_preflight_last_bounced") is True
    out = api_preflight({**base, **granted, "attempts": 2}, _rt(ctx))
    assert out["api_preflight_report"] and "api_preflight_last_bounced" not in out
    out = api_preflight({**base, **granted, "attempts": 3}, _rt(ctx))
    assert out["api_preflight_report"] and out["api_preflight_last_bounced"] is True


def test_the_retry_prompt_counts_the_grace_attempt():
    ctx = _ctx(4)
    state = {"grace_attempt": {"attempt": 5, "reason": "the two checks disagreed"}}
    assert grace_note(state, 4, ctx) is None and grace_note({}, 5, ctx) is None
    note = grace_note(state, 5, ctx)
    assert note == ("**This is one extra attempt beyond the usual 4, granted once because the "
                    "two checks disagreed. No further attempt follows.**")
    text = render_retry_context(
        attempts=5, max_attempts=attempt_cap(state, ctx), last_code="print(1)",
        last_stderr=None, last_stdout="1", last_returncode=None, last_timed_out=None,
        last_fix_suggestion=None, error_history=[], last_step_feedback="x", grace_note=note)
    assert text.startswith("**Attempt 5 of 5 (1 remaining).**")
    assert text.index("LAST CHANCE") < text.index(note) < text.index("The previous attempt's code")
    plain = render_retry_context(
        attempts=4, max_attempts=4, last_code="print(1)", last_stderr=None, last_stdout="1",
        last_returncode=None, last_timed_out=None, last_fix_suggestion=None, error_history=[],
        last_step_feedback="x")
    assert "extra attempt" not in plain


def _run_step(tmp_path, monkeypatch, step, codes, answers, cap):
    _script_models(monkeypatch, codes, answers)
    out = dr_nodes.run_step(
        {"plan": Plan(sub_tasks=[step]), "step_index": 1, "work_dir": str(tmp_path)},
        _rt(_ctx(cap)))
    return out["step_outcomes"][-1]


def test_the_run_record_says_which_step_used_a_grace_attempt_and_why(tmp_path, monkeypatch):
    _seed(tmp_path, "a")
    outcome = _run_step(tmp_path, monkeypatch, MISREAD, [WRITE_OWN, REWRITE_BOTH, LOAD_OWN],
                        [ONLY_READS, PASS], cap=2)
    assert outcome["fulfilled"] is True and outcome["attempts"] == 3
    assert outcome["grace_attempt"] is True
    assert "`data/a.json`" in outcome["grace_reason"]
    assert "exhausted" not in outcome
    saved = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())
    assert saved["outcomes"][-1]["grace_attempt"] is True
    assert saved["outcomes"][-1]["grace_reason"] == outcome["grace_reason"]


def test_a_step_that_fails_its_grace_attempt_has_spent_its_budget(tmp_path, monkeypatch):
    """cap + 1 attempts, not fulfilled: `exhausted`, so the replanner may answer it, as
    for any step that used every attempt it had."""
    _seed(tmp_path, "a")
    outcome = _run_step(tmp_path, monkeypatch, MISREAD, [WRITE_OWN, REWRITE_BOTH, LOAD_OWN],
                        [ONLY_READS, REJECT], cap=2)
    assert outcome["fulfilled"] is False and outcome["attempts"] == 3
    assert outcome["grace_attempt"] is True and outcome["exhausted"] is True
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert (status["status"], status["attempts"]) == ("halted", 3)


def test_a_step_without_one_has_no_grace_fields(tmp_path, monkeypatch):
    _seed(tmp_path, "a")
    outcome = _run_step(tmp_path, monkeypatch, STEP, [WRITE_OWN], [REJECT], cap=2)
    assert outcome["attempts"] == 2 and outcome["exhausted"] is True
    assert "grace_attempt" not in outcome and "grace_reason" not in outcome
    assert outcome_fields({}) == {} and outcome_fields(None) == {}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
