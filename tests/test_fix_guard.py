"""A review's fix step that breaks the answer, and the version put back after one fails (`workflow/fix_guard.py`).

The sequence replayed here, with made-up values: a step gives a good answer; review round 1 raises objections and
its fix step writes a non-finite number where the answer had a finite one, which the step evaluator passes; review
round 2 names that fault; the second fix step fails, and the outputs went back to the version round 2 had just
rejected. No model and no network: the reviewer, the sub-graphs and the models are scripted.

    PYTHONPATH=. python -m pytest tests/test_fix_guard.py
"""

import json
import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr
from cmbagent_lg.deep_research.graph import build_deep_research_graph
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug.output_postcondition import output_postcondition
from cmbagent_lg.self_debug.schemas import EngineerResponse, StepVerdict
from cmbagent_lg.workflow import deadline as D
from cmbagent_lg.workflow import fix_guard as G
from cmbagent_lg.workflow import review

FIX = Step(sub_task="check the findings", sub_task_agent="engineer", bullet_points=["x"], kind="review")
GOOD = '{"fit": {"slope": 1.5, "offset": 2.0}, "n": 3}'
BROKEN = '{"fit": {"slope": -Infinity, "offset": 2.0}, "n": 3}'
FIXED = '{"fit": {"slope": 1.25, "offset": 2.0}, "n": 3}'


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def ctx(**kw):
    return PlanContext(**{"main_task": "t", "workflow": "staged", "final_review": True, **kw})


def _rt(c=None):
    return types.SimpleNamespace(context=c or ctx())


def _lost(tmp_path, before, after, name="answer.json"):
    for d, text in (("a", before), ("b", after)):
        (tmp_path / d).mkdir(exist_ok=True)
        (tmp_path / d / name).write_text(text)
    return [(e["entry"], e["before"], e["after"]) for e in G.lost_numbers(tmp_path / "a", tmp_path / "b")]


# ── the numbers a fix step lost ──────────────────────────────────────────


@pytest.mark.parametrize("after, shown", [("-Infinity", "-Infinity"), ("Infinity", "Infinity"), ("NaN", "NaN"),
                                          ("null", "null"), ('"nan"', "nan"), ('"-inf"', "-inf"), ("1e999", "Infinity")])
def test_a_finite_number_that_became_non_finite_is_named(tmp_path, after, shown):
    got = _lost(tmp_path, '{"fit": {"slope": [1, 2.5]}}', '{"fit": {"slope": [1, %s]}}' % after)
    assert got == [("fit.slope[1]", "2.5", shown)]


@pytest.mark.parametrize("before, after", [
    ('{"a": NaN, "b": 1}', '{"a": NaN, "b": 2}'),                 # non-finite before and after
    ('{"a": null, "b": 1}', '{"a": -Infinity, "b": 1}'),          # non-finite before, in another way
    ('{"a": NaN}', '{"a": 4}'),                                   # repaired
    ('{"a": 1}', '{"a": 2, "new": NaN}'),                         # an entry that was not there
    ('{"a": 1, "b": 2}', '{"a": 1}'),                             # an entry that is gone
    ('{"a": "text", "ok": true}', '{"a": null, "ok": null}'),     # not numbers
    ('{"a": [1, NaN, 3]}', '{"a": [0, 1, NaN, 3]}'),              # an earlier NaN moved by an insertion
    ('{"a": {"note": "x"}}', '{"a": null}'),                      # a section that held no number
    ('{"a": 1}', '{"a": '),                                       # no longer parses: not compared
    ('{"a": %d}' % 10 ** 400, '{"a": 1, "b": 0}'),                # an integer no float can hold
])
def test_what_is_not_a_lost_number(tmp_path, before, after):
    assert _lost(tmp_path, before, after) == []


def test_a_section_that_became_null_and_a_longer_list(tmp_path):
    assert _lost(tmp_path, '{"fit": {"slope": 1}}', '{"fit": null}') == [("fit", "finite numbers", "null")]
    assert _lost(tmp_path, "[1, 2]", "[1, NaN, 3]") == [("[1]", "2", "NaN")]


def test_tables_and_json_lines(tmp_path):
    assert _lost(tmp_path, "x,y\n1,2.5\n2,\n", "x,y\n1,\n2,\n", "t.csv") == [("y[0]", "2.5", '""')]
    assert _lost(tmp_path, "x\ty\n1\t2.5\n", "x\ty\n1\tinf\n", "u.tsv")[-1] == ("y[0]", "2.5", "inf")
    (tmp_path / "a" / "t.csv").unlink()
    (tmp_path / "a" / "u.tsv").unlink()
    assert _lost(tmp_path, '{"a": 1}\n{"a": 2}\n', '{"a": 1}\n{"a": NaN}\n', "v.jsonl") == [("[1].a", "2", "NaN")]


def _fix_state(wd, attempts=1, step=FIX, **kw):
    (wd / "codebase").mkdir(exist_ok=True)
    (wd / "codebase" / "step_2.py").write_text("print(1)\n")
    return {"step": step, "step_number": 2, "work_dir": str(wd), "attempts": attempts, "execution_returncode": 0,
            "execution_stderr": "", "execution_timed_out": False, "data_manifest": [], **kw}


def test_the_post_run_check_sends_the_fix_back_and_names_the_entries(tmp_path):
    (tmp_path / "answer.json").write_text(GOOD)
    review.backup_outputs(tmp_path, "pre_review_1")
    (tmp_path / "answer.json").write_text(BROKEN)
    for c in (ctx(), ctx(check_declared_outputs=False)):
        out = output_postcondition(_fix_state(tmp_path), _rt(c))
        v = out["current_execution_verdict"]
        assert out["output_postcondition_rejected"] == "lost_numbers" and v.status == "failure"
        assert "`answer.json`: `fit.slope` was 1.5, is now -Infinity" in v.fix_suggestion
        assert v.fix_suggestion in out["execution_stderr"] and "fit.slope" in out["error_history"][0]
        assert out["deterministic_messages"][0]["paths"] == ["answer.json"]
    # A crash explains itself, another step is never compared, and a good fix passes.
    crashed = output_postcondition(_fix_state(tmp_path, execution_returncode=1), _rt())
    assert crashed["output_postcondition_rejected"] is None and "current_execution_verdict" not in crashed
    own = FIX.model_copy(update={"kind": None})
    assert output_postcondition(_fix_state(tmp_path, step=own), _rt())["output_postcondition_rejected"] is None
    (tmp_path / "answer.json").write_text(FIXED)
    assert output_postcondition(_fix_state(tmp_path), _rt())["output_postcondition_rejected"] is None


def test_the_engineer_reads_the_entries_and_repairs_them(tmp_path, monkeypatch):
    """The whole self_debug graph: attempt 1 of a fix step loses a number, no evaluator is asked about it, and the
    second attempt's prompt names the entry."""
    from cmbagent_lg.self_debug import nodes as sd
    from cmbagent_lg.self_debug.graph import graph
    from cmbagent_lg.self_debug.schemas import ExecutionVerdict

    prompts, judged = [], []
    code = "if __name__ == '__main__':\n    open('answer.json', 'w').write('''%s''')\n    print('done')\n"
    codes = [code % BROKEN, code % FIXED]

    class Model:
        schema = None

        def with_structured_output(self, schema):
            self.schema = schema
            return self

        def invoke(self, msgs, config=None):
            if self.schema is None:
                prompts.append(msgs[0].content)
                return types.SimpleNamespace(text=codes[len(prompts) - 1])
            if self.schema is EngineerResponse:
                return EngineerResponse(python_code=msgs[1].content, code_explanation="x")
            judged.append(self.schema.__name__)
            return ExecutionVerdict(status="success") if self.schema is ExecutionVerdict else StepVerdict(fulfilled=True)

    for role in ("_proposer", "_formatter", "_critic"):
        monkeypatch.setattr(sd, role, lambda _c: Model())
    (tmp_path / "answer.json").write_text(GOOD)
    review.backup_outputs(tmp_path, "pre_review_1")
    c = PlanContext(main_task="t", enable_preflight=False, enable_intent_gate=False, vlm_enabled=False,
                    max_n_attempts=3, enable_api_preflight=False)
    out = graph.invoke({"step": FIX, "step_number": 2, "work_dir": str(tmp_path)}, context=c)
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 2 and len(judged) == 2
    assert "`fit.slope` was 1.5, is now -Infinity" in prompts[1] and "fit.slope" not in prompts[0]
    assert (tmp_path / "answer.json").read_text() == FIXED


# ── which version stands ─────────────────────────────────────────────────


def _versions(wd, *texts):
    """`texts` as the copies pre_review_1, 2, ...; then the outputs of the fix step that failed."""
    for k, text in enumerate(texts, 1):
        (wd / "answer.json").write_text(text)
        review.backup_outputs(wd, f"pre_review_{k}")
    (wd / "answer.json").write_text('{"half": "written"}')


def test_an_accepted_fix_stands_and_a_version_that_lost_a_number_does_not(tmp_path):
    _versions(tmp_path, GOOD, FIXED)
    c = G.choose_version(tmp_path, 2)
    assert (c["version"], c["passed_over"]) == ("pre_review_2", []) and "newest version" in c["why"]
    _versions(tmp_path, GOOD, BROKEN)
    c = G.choose_version(tmp_path, 2)
    assert c["version"] == "pre_review_1" and c["passed_over"][0]["version"] == "pre_review_2"
    assert "fit.slope was 1.5, is -Infinity" in c["why"]
    # The third version repeats the loss of the second: both are passed over.
    _versions(tmp_path, GOOD, BROKEN, BROKEN.replace("2.0", "2.5"))
    assert G.choose_version(tmp_path, 3)["version"] == "pre_review_1"
    # What was not finite in the first version counts against none.
    _versions(tmp_path, BROKEN, BROKEN.replace("2.0", "2.5"), BROKEN.replace("2.0", "3.0"))
    assert G.choose_version(tmp_path, 3)["version"] == "pre_review_3"


def test_without_the_copy_from_before_the_step_no_older_one_stands_in(tmp_path):
    _versions(tmp_path, GOOD)
    c = G.choose_version(tmp_path, 2)
    assert c["version"] == "pre_review_2" and "error" in review.restore_before_fix(tmp_path, 2)["restore"]


# ── the deep_research graph ──────────────────────────────────────────────


def _run(monkeypatch, wd, writes, rounds, c=None, guard=True):
    """One engineer step and a closing researcher step; `writes` are (text of answer.json, fulfilled) of the engineer
    step and of each fix step in turn, `rounds` the titles each review round finds. (final state, round records)."""
    writes, rounds, asked = list(writes), list(rounds), []

    def engineer(inp, context=None):
        n = inp["step_number"]
        text, ok = writes.pop(0)
        (wd / "answer.json").write_text(text)
        (wd / "codebase").mkdir(exist_ok=True)
        (wd / "codebase" / f"step_{n}.py").write_text(f"# {text}\n")
        (wd / "logs").mkdir(exist_ok=True)
        (wd / "logs" / f"step_{n}_data_manifest.json").write_text(json.dumps({"files": [{"path": "answer.json"}]}))
        return {"step_number": n, "attempts": 1, "execution_stdout": text,
                "current_code": EngineerResponse(python_code="x", code_explanation="x"),
                "current_step_verdict": StepVerdict(fulfilled=ok, feedback="" if ok else "out of time")}

    def researcher(inp, context=None):
        asked.append(inp["previous_steps_execution_summary"])
        return {"step_number": inp["step_number"], "attempts": 1, "current_report": "r",
                "current_step_verdict": StepVerdict(fulfilled=True)}

    def reviewer(*a, **k):
        titles = rounds.pop(0)
        return {"verdict": "findings" if titles else "ok", "findings": [{"title": t, "action": "a"} for t in titles]}

    monkeypatch.setattr(dr, "self_debug_graph", types.SimpleNamespace(invoke=engineer))
    monkeypatch.setattr(dr, "researcher_graph", types.SimpleNamespace(invoke=researcher))
    monkeypatch.setattr(dr, "adaptive_review", lambda state, runtime: {})
    monkeypatch.setattr(review, "review_once", reviewer)
    if not guard:
        monkeypatch.setattr(G, "lost_by_fix", lambda *a: [])
    plan = Plan(sub_tasks=[Step(sub_task="compute", sub_task_agent="engineer", bullet_points=[]),
                           Step(sub_task="write up", sub_task_agent="researcher", bullet_points=[])])
    final = build_deep_research_graph().invoke({"plan": plan, "work_dir": str(wd)}, context=c or ctx(),
                                               config={"recursion_limit": 60})
    assert not writes and len(asked) == 1
    recs = [json.loads(p.read_text()) for p in sorted((wd / "logs").glob("review_round_*.json"))]
    return final, recs, asked[0]


def test_the_sequence_ends_with_the_good_answer_at_the_first_fix(monkeypatch, tmp_path):
    final, recs, seen = _run(monkeypatch, tmp_path, [(GOOD, True), (BROKEN, True)], [["objection"]])
    assert (tmp_path / "answer.json").read_text() == GOOD
    fix = final["step_outcomes"][1]
    assert fix["review_step_failed"] and "fit.slope was 1.5, is -Infinity" in fix["review_reason"]
    assert fix["review_restore"]["version"] == "pre_review_1" and "review_fix_undone" not in fix
    assert recs[0]["after_failed_fix"]["version"] == "pre_review_1" and len(recs) == 1
    assert "the findings of review 1 on them stay open" in seen
    assert json.loads((tmp_path / "logs" / "analysis_status.json").read_text())["status"] == "complete"


def test_a_broken_version_that_was_accepted_is_not_put_back(monkeypatch, tmp_path):
    """The rule for the version on its own: the guard is off, as in the run the sequence comes from."""
    final, recs, seen = _run(monkeypatch, tmp_path, [(GOOD, True), (BROKEN, True), ('{"half": 1}', False)],
                             [["objection"], ["the slope is not finite"]], guard=False)
    assert (tmp_path / "answer.json").read_text() == GOOD
    assert not (tmp_path / "codebase" / "step_2.py").exists() and (tmp_path / "codebase" / "step_1.py").exists()
    first, second = final["step_outcomes"][1:3]
    assert second["review_restore"]["version"] == "pre_review_1" and "pre_review_2 was passed over" in second["reason"]
    assert first["review_fix_undone"]["by_step"] == 3 and first["fulfilled"]
    assert recs[1]["after_failed_fix"]["version"] == "pre_review_1" and "after_failed_fix" not in recs[0]
    # Nothing of the undone step reaches the report step or a harvest of the manifests.
    assert "Infinity" not in seen.replace("is -Infinity", "") and GOOD in seen
    for n in (2, 3):
        assert json.loads((tmp_path / "logs" / f"step_{n}_data_manifest.json").read_text())["files"] == []
    saved = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())["outcomes"]
    assert saved[1]["review_fix_undone"]["version"] == "pre_review_1"


def test_a_good_fix_survives_a_later_round_with_only_minor_findings(monkeypatch, tmp_path):
    final, recs, seen = _run(monkeypatch, tmp_path, [(GOOD, True), (FIXED, True), ('{"half": 1}', False)],
                             [["wrong factor"], ["a minor remark"]])
    assert (tmp_path / "answer.json").read_text() == FIXED and (tmp_path / "codebase" / "step_2.py").exists()
    first, second = final["step_outcomes"][1:3]
    assert "review_fix_undone" not in first and second["review_restore"]["version"] == "pre_review_2"
    assert "the findings of review 2 on them stay open" in second["reason"] and FIXED in seen
    assert json.loads((tmp_path / "logs" / "step_2_data_manifest.json").read_text())["files"]


def test_a_fix_that_is_fine_and_a_number_already_lost_change_nothing(monkeypatch, tmp_path):
    for k, (first, fixed) in enumerate([(GOOD, FIXED), (BROKEN, BROKEN.replace("2.0", "2.5"))]):
        wd = tmp_path / str(k)
        wd.mkdir()
        final, recs, _ = _run(monkeypatch, wd, [(first, True), (fixed, True)], [["wrong factor"], []])
        assert (wd / "answer.json").read_text() == fixed
        assert [sorted(o) for o in final["step_outcomes"][:2]] == [["attempts", "escalated", "fulfilled",
                                                                    "step_number"]] * 2
        assert len(recs) == 2 and not any("after_failed_fix" in r for r in recs)


# ── the workflow deadline ────────────────────────────────────────────────


def _cut(wd, n, k, rc, accepted=False):
    """Step `n`, the fix step of round `k`, cut at the deadline after a run of its script that ended with `rc` (or
    accepted by the step evaluator just as the deadline came)."""
    (wd / "codebase").mkdir(exist_ok=True)
    (wd / "codebase" / f"step_{n}.log").write_text(f"# returncode={rc} timed_out=False elapsed=5.0s\n")
    (wd / "logs" / f"review_round_{k}.json").write_text("{}")
    own = Step(sub_task="compute", sub_task_agent="engineer", bullet_points=[])
    state = {"plan": Plan(sub_tasks=[own] + [FIX] * (n - 1)), "work_dir": str(wd), "review_rounds_done": k,
             "step_outcomes": [{"step_number": i, "fulfilled": True} for i in range(1, n)],
             "step_summaries": [f"### Step {i}" for i in range(1, n)]}
    sub = {"deadline_reached": "workflow deadline", "attempts": 1,
           "current_step_verdict": StepVerdict(fulfilled=accepted)}
    out = dr._step_result(state, _rt(ctx(workflow_deadline=D.now() + 500)), state["plan"], FIX, n, sub, None,
                          started=D.now())
    rec = json.loads((wd / "logs" / f"review_round_{k}.json").read_text()).get("after_failed_fix")
    return out["step_outcomes"][-1].get("deadline_cut"), out, rec


def test_a_fix_cut_short_goes_back_by_the_same_rule(tmp_path):
    _versions(tmp_path, GOOD, BROKEN)
    cut, out, rec = _cut(tmp_path, 3, 2, rc=1)
    assert cut["kept"] is False and cut["rolled_back_to"] == rec["version"] == "pre_review_1"
    assert (tmp_path / "answer.json").read_text() == GOOD
    undone = out["step_outcomes"][1]["review_fix_undone"]
    assert undone["version"] == "pre_review_1" and "passed over" in undone["why"]
    assert "undone" in out["step_summaries"][1] and out["step_summaries"][0] == "### Step 1"
    _versions(tmp_path, GOOD, FIXED)
    cut, out, rec = _cut(tmp_path, 3, 2, rc=1)
    assert cut["rolled_back_to"] == "pre_review_2" and (tmp_path / "answer.json").read_text() == FIXED
    assert "review_fix_undone" not in out["step_outcomes"][1]


def _clean_fix(wd, rejected):
    """Copy 1 holds the good answer; the fix step's attempt 1 ran clean and wrote a finite answer, copied as its
    clean run; the step evaluator rejected it or never judged it."""
    _versions(wd, GOOD)
    (wd / "answer.json").write_text(FIXED)
    D.keep_clean_run(wd, 2, 1)
    verdict = wd / "logs" / "step_2_verdict_failure_1.json"
    verdict.unlink(missing_ok=True)
    if rejected:
        verdict.write_text('{"fulfilled": false}')


@pytest.mark.parametrize("rejected, judged", [(True, "rejected by the step evaluator"),
                                              (False, "not judged by the step evaluator")])
@pytest.mark.parametrize("rc", [0, 1])
def test_a_clean_run_of_a_fix_does_not_stand_at_the_deadline_unless_accepted(tmp_path, rejected, judged, rc):
    """The outputs on disk after a clean last run (rc 0), or the copy of an earlier clean run (rc 1): neither stands,
    and the outputs go back to the version `choose_version` gives."""
    _clean_fix(tmp_path, rejected)
    cut, out, rec = _cut(tmp_path, 2, 1, rc=rc)
    assert cut["kept"] is False and cut["rolled_back_to"] == rec["version"] == "pre_review_1"
    assert (tmp_path / "answer.json").read_text() == GOOD and "restored_from" not in cut
    want = (["last run"] if rc == 0 else []) + ["post_run_2_1"]
    assert [x["version"] for x in cut["not_kept"]] == [x["version"] for x in rec["not_kept"]] == want
    assert all(judged in x["why"] and x["attempt"] == 1 for x in cut["not_kept"])
    assert out["step_outcomes"][-1]["fulfilled"] is False


def test_a_fix_cut_without_a_clean_run_records_nothing_not_kept(tmp_path):
    _versions(tmp_path, GOOD)
    cut, _, rec = _cut(tmp_path, 2, 1, rc=1)
    assert cut["rolled_back_to"] == "pre_review_1" and "not_kept" not in cut and "not_kept" not in rec


def test_a_fix_accepted_as_the_deadline_comes_keeps_its_outputs_as_before(tmp_path):
    _clean_fix(tmp_path, rejected=False)
    cut, out, rec = _cut(tmp_path, 2, 1, rc=0, accepted=True)
    assert cut is None and rec is None and out["step_outcomes"][-1]["fulfilled"] is True
    assert (tmp_path / "answer.json").read_text() == FIXED


def test_a_step_that_is_not_a_fix_keeps_its_clean_run_at_the_deadline_as_before(tmp_path):
    own = Step(sub_task="compute", sub_task_agent="engineer", bullet_points=[])
    _clean_fix(tmp_path, rejected=True)
    (tmp_path / "codebase").mkdir(exist_ok=True)
    (tmp_path / "codebase" / "step_2.log").write_text("# returncode=1 timed_out=False elapsed=5.0s\n")
    outcome = {"step_number": 2, "fulfilled": False}
    dr._deadline_fields({"plan": Plan(sub_tasks=[own, own]), "work_dir": str(tmp_path)}, own, 2,
                        {"deadline_reached": "workflow deadline"}, outcome, D.now())
    assert outcome["deadline_cut"]["restored_from"] == "post_run_2_1" and "not_kept" not in outcome["deadline_cut"]
    assert (tmp_path / "answer.json").read_text() == FIXED
