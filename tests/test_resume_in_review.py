"""A run stopped around the independent review is resumed inside the review (`workflow/review.py`: `at_resume`,
`before_fix_step`; `deep_research/nodes.py`: `run_step`).

What happened to one run: a plan of 8 steps, the last a researcher's report. After its 7 engineer steps review round
1 had findings and its fix step ran as step 8; round 2 had one finding, its fix step was inserted as step 9 and the
process was stopped inside it. The run record still held the plan from before that insertion, so a resume started
at the report step with the files of the half-run fix step in the run directory, or, where the caller's plan file
was older still, past the end of the plan.

Each test lays out a small run directory with the files such a run leaves (the run record, the review round records,
the copies taken before each fix step, the files of a stopped fix step) and resumes it as a caller does: the plan, the
outcomes and summaries of the completed steps, and the step to start at. No model and no network: the reviewer and
the sub-graphs are scripted.

    PYTHONPATH=. python -m pytest tests/test_resume_in_review.py
"""

import json
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg import persistence
from cmbagent_lg.context import PlanContext
from cmbagent_lg.deep_research import nodes as dr
from cmbagent_lg.deep_research.graph import build_deep_research_graph
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug.schemas import EngineerResponse, StepVerdict
from cmbagent_lg.workflow import review

N_ENGINEER = 3
ANSWER = '{"fit": {"slope": 1.5}, "n": 3}'
AFTER_FIX_1 = '{"fit": {"slope": 1.25}, "n": 3}'
FINDING_1 = {"title": "the weight omits a factor", "evidence": "codebase/step_3.py:2", "action": "apply it and rerun"}
FINDING_2 = {"title": "the second fit still omits the measure", "evidence": "codebase/step_4.py:1",
             "action": "apply the measure; replace the outputs if the change exceeds rounding"}


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def ctx(**kw):
    return PlanContext(**{"main_task": "t", "workflow": "staged", "final_review": True, **kw})


def _rt(c=None):
    return types.SimpleNamespace(context=c or ctx())


def _own_plan():
    """The plan as planned: `N_ENGINEER` engineer steps and the researcher's report."""
    return Plan(sub_tasks=[Step(sub_task=f"compute part {i}", sub_task_agent="engineer", bullet_points=[f"do {i}"])
                           for i in range(1, N_ENGINEER + 1)]
                + [Step(sub_task="write the results", sub_task_agent="researcher", bullet_points=["write"])],
                workflow="staged")


def _with_fix(plan, after, findings):
    """`plan` with the step the review inserts after step `after` for `findings`."""
    tasks = list(plan.sub_tasks)
    tasks.insert(after, Step(sub_task=review.WORKFLOW_YAML["review_step"].strip(), sub_task_agent="engineer",
                             kind="review", bullet_points=list(review.WORKFLOW_YAML["review_bullets"])
                             + review.format_findings(findings)))
    return plan.model_copy(update={"sub_tasks": tasks})


def test_the_fix_step_is_the_one_the_review_inserts():
    assert review.fix_step([FINDING_1]) == _with_fix(_own_plan(), 0, [FINDING_1]).sub_tasks[0]


def _outcomes(n):
    return [{"step_number": i, "fulfilled": True, "attempts": 1, "escalated": False} for i in range(1, n + 1)]


def _summaries(plan, n):
    return [f"### Step {i} ({plan.sub_tasks[i - 1].sub_task_agent}): {plan.sub_tasks[i - 1].sub_task}\n\ncode {i}"
            for i in range(1, n + 1)]


def _engineer_outputs(wd, upto=N_ENGINEER):
    for sub in ("codebase", "data", "logs", "planning"):
        (wd / sub).mkdir(parents=True, exist_ok=True)
    for i in range(1, upto + 1):
        (wd / "codebase" / f"step_{i}.py").write_text(f"# part {i}\nprint({i})\n")
        (wd / "data" / f"part_{i}.csv").write_text(f"k,v\n{i},{i * 2}\n")
    (wd / "data" / "answer.json").write_text(ANSWER)


def _round_record(wd, k, after, verdict, findings, **extra):
    """`logs/review_round_K.json` with the keys the review writes."""
    (wd / "logs" / f"review_round_{k}.json").write_text(json.dumps({
        "round": k, "after_step": after, "verdict": verdict, "verdict_models": ["m"], "configured_models": ["m"],
        "reviews_failed": 0, "review_unavailable": False, "review_partial": False, "partial_code": False,
        "omitted_code": [], "task_cut": False, "not_seen": [], "finding_candidates": [],
        "review_partial_note": "", "reviews": [{"verdict": verdict, "findings": findings}],
        "findings_sent": findings, "delivered": {"data/answer.json": ANSWER}, "follows_fix": k > 1, **extra},
        indent=1))


def _record(wd, plan, n_done):
    """The run record as the engine writes it, and the caller's plan file."""
    persistence.save_deep_research_summary(wd, plan, _outcomes(n_done), _summaries(plan, n_done))
    return json.loads((wd / "logs" / "deep_research_run.json").read_text())


def _stopped_fix_step_files(wd, n, half_applied=True):
    """What a fix step stopped in its fourth attempt leaves under its number, and a half-applied fix in the
    outputs."""
    logs, cb = wd / "logs", wd / "codebase"
    for a in (1, 2, 3, 4):
        (logs / f"step_{n}_loop_attempt_{a}.jsonl").write_text(json.dumps({"kind": "start", "step": n, "attempt": a}))
    (logs / f"step_{n}_loop_attempt_1_report.md").write_text("stopped at the tool-call budget with no script")
    (logs / f"step_{n}_final_run.json").write_text(json.dumps({"step_number": n, "attempt": 3, "returncode": 1}))
    (logs / f"step_{n}_execution_verdict.json").write_text(json.dumps({"status": "failure"}))
    (logs / f"step_{n}_history.json").write_text(json.dumps({"step_number": n, "runs": []}))
    (logs / f"step_{n}_data_manifest.json").write_text(json.dumps({"step_number": n, "attempt": 3, "files": []}))
    (cb / f"step_{n}.py").write_text("raise SystemExit('the attempt has no script')\n")
    (cb / f"step_{n}.log").write_text("# returncode=1 timed_out=False elapsed=0.1s\n")
    if half_applied:
        (wd / "data" / "answer.json").write_text('{"fit": {"slope": "half written"}}')
        (wd / "data" / "from_the_stopped_fix.csv").write_text("k,v\n")
        (wd / "data" / "part_2.csv").unlink()


def _stopped_in_second_fix(wd, record_has_the_step=False, half_applied=True):
    """The run directory of the run described above, scaled down: fix step 1 ran as step N+1; round 2 had a finding;
    the process was stopped inside fix step 2 (step N+2). (the plan and the number of outcomes of the run record)"""
    n = N_ENGINEER
    _engineer_outputs(wd)
    _round_record(wd, 1, n, "findings", [FINDING_1])
    review.backup_outputs(wd, "pre_review_1")
    (wd / "codebase" / f"step_{n + 1}.py").write_text("# fix 1\n")
    (wd / "data" / "answer.json").write_text(AFTER_FIX_1)
    plan = _with_fix(_own_plan(), n, [FINDING_1])
    _round_record(wd, 2, n + 1, "findings", [FINDING_2])
    review.backup_outputs(wd, "pre_review_2")
    if record_has_the_step:
        plan = _with_fix(plan, n + 1, [FINDING_2])
    _record(wd, plan, n + 1)
    persistence.save_final_plan(_own_plan(), wd)                 # the caller's plan file, never rewritten since
    _stopped_fix_step_files(wd, n + 2, half_applied)
    return plan, n + 1


class _Run:
    """The scripted sub-graphs and reviewer of one resumed run."""

    def __init__(self, monkeypatch, wd, fix_ok=True, fix_writes=None, reviews=()):
        self.wd, self.engineer_calls, self.researcher_calls, self.review_calls = wd, [], [], []
        self.fix_ok, self.fix_writes, self.reviews = fix_ok, fix_writes, list(reviews)
        monkeypatch.setattr(dr, "self_debug_graph", types.SimpleNamespace(invoke=self.engineer))
        monkeypatch.setattr(dr, "researcher_graph", types.SimpleNamespace(invoke=self.researcher))
        monkeypatch.setattr(dr, "adaptive_review", lambda state, runtime: {})
        monkeypatch.setattr(review, "review_once", self.reviewer)

    def engineer(self, inp, context=None):
        n, step = inp["step_number"], inp["step"]
        wd = self.wd
        self.engineer_calls.append({
            "n": n, "kind": step.kind, "bullets": list(step.bullet_points),
            "answer": (wd / "data" / "answer.json").read_text(),
            "data": sorted(p.name for p in (wd / "data").iterdir()),
            "own_files": sorted(p.name for p in list((wd / "logs").glob(f"step_{n}_*")) if p.is_file())
            + sorted(p.name for p in (wd / "codebase").glob(f"step_{n}.*"))})
        if self.fix_writes is not None:
            (wd / "data" / "answer.json").write_text(self.fix_writes)
        (wd / "codebase" / f"step_{n}.py").write_text(f"# the check of step {n}\n")
        (wd / "logs" / f"step_{n}_data_manifest.json").write_text(
            json.dumps({"files": [{"path": "data/answer.json"}]}))
        return {"step_number": n, "attempts": 1, "execution_stdout": "ok",
                "current_code": EngineerResponse(python_code="x", code_explanation="x"),
                "current_step_verdict": StepVerdict(fulfilled=self.fix_ok,
                                                    feedback="" if self.fix_ok else "attempts used up")}

    def researcher(self, inp, context=None):
        self.researcher_calls.append({"n": inp["step_number"],
                                      "answer": (self.wd / "data" / "answer.json").read_text(),
                                      "data": sorted(p.name for p in (self.wd / "data").iterdir())})
        return {"step_number": inp["step_number"], "attempts": 1, "current_report": "r",
                "current_step_verdict": StepVerdict(fulfilled=True)}

    def reviewer(self, work_dir, c, model_name=None, previous=None):
        self.review_calls.append(previous)
        findings = self.reviews.pop(0)
        return {"verdict": "findings" if findings else "ok", "findings": findings, "model": "m"}

    def resume(self, plan, at, n_done=None, c=None, **state):
        n_done = at - 1 if n_done is None else n_done
        return build_deep_research_graph().invoke(
            {"plan": plan, "work_dir": str(self.wd), "step_index": at, "step_outcomes": _outcomes(n_done),
             "step_summaries": _summaries(plan, n_done), **state},
            context=c or ctx(), config={"recursion_limit": 60})


DATA_BEFORE_FIX_2 = ["answer.json", "part_1.csv", "part_2.csv", "part_3.csv"]


# ── the insertion of a fix step is in the run record ─────────────────────


def test_inserting_the_fix_step_writes_the_run_record_with_it(tmp_path, monkeypatch):
    _engineer_outputs(tmp_path)
    plan = _own_plan()
    monkeypatch.setattr(review, "review_once", lambda *a, **k: {"verdict": "findings", "findings": [FINDING_1]})
    n = N_ENGINEER
    out = review.independent_review(
        {"plan": plan, "work_dir": str(tmp_path), "step_index": n + 1, "step_outcomes": _outcomes(n),
         "step_summaries": _summaries(plan, n)}, _rt())
    assert out["review_inserted"] and len(out["plan"].sub_tasks) == n + 2
    saved = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())
    assert saved["n_steps"] == n + 2 and len(saved["outcomes"]) == n and len(saved["step_summaries"]) == n
    assert saved["plan"]["sub_tasks"][n]["kind"] == "review"
    assert any(FINDING_1["title"] in b for b in saved["plan"]["sub_tasks"][n]["bullet_points"])
    assert saved["plan"]["sub_tasks"][n + 1]["sub_task_agent"] == "researcher"
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert status["status"] != "complete" and status["n_steps"] == n + 2


# ── a fix step starts from the copy taken before it ──────────────────────


def test_a_fix_step_resumed_from_a_record_that_holds_it_starts_from_the_copy(tmp_path, monkeypatch):
    """The record written at the insertion: the resume starts at the fix step itself."""
    plan, n_done = _stopped_in_second_fix(tmp_path, record_has_the_step=True)
    assert plan.sub_tasks[n_done].kind == "review"
    run = _Run(monkeypatch, tmp_path, fix_writes='{"fit": {"slope": 1.2}, "n": 3}')
    final = run.resume(plan, n_done + 1)
    (fix,) = run.engineer_calls
    assert fix["n"] == n_done + 1 and fix["kind"] == "review"
    assert fix["answer"] == AFTER_FIX_1 and fix["data"] == DATA_BEFORE_FIX_2     # changed back, removed, put back
    assert fix["own_files"] == []                                                # the stopped pass's files are aside
    aside = list((tmp_path / "logs").glob(f"step_{n_done + 1}_interrupted_*"))
    assert len(aside) == 1 and (aside[0] / f"step_{n_done + 1}_loop_attempt_4.jsonl").is_file()
    assert (aside[0] / "codebase" / f"step_{n_done + 1}.py").read_text().startswith("raise SystemExit")
    assert run.review_calls == [] and [r["n"] for r in run.researcher_calls] == [n_done + 2]
    assert run.researcher_calls[0]["answer"] == '{"fit": {"slope": 1.2}, "n": 3}'
    assert [o["step_number"] for o in final["step_outcomes"]] == list(range(1, n_done + 3))
    assert all(o["fulfilled"] for o in final["step_outcomes"])


def test_a_fix_step_that_goes_straight_from_the_review_changes_nothing_before_it(tmp_path, monkeypatch):
    """An uninterrupted run: the copy was taken a moment ago, nothing is put back, removed or moved aside."""
    _engineer_outputs(tmp_path)
    before = {p.name: p.stat().st_mtime_ns for p in (tmp_path / "data").iterdir()}
    run = _Run(monkeypatch, tmp_path, reviews=[[FINDING_1], []])
    final = build_deep_research_graph().invoke(
        {"plan": _own_plan(), "work_dir": str(tmp_path), "step_index": N_ENGINEER,
         "step_outcomes": _outcomes(N_ENGINEER - 1), "step_summaries": _summaries(_own_plan(), N_ENGINEER - 1),
         "review_rounds_done": 0}, context=ctx(), config={"recursion_limit": 60})
    last_engineer, fix = run.engineer_calls
    assert (last_engineer["kind"], fix["kind"]) == (None, "review") and fix["data"] == DATA_BEFORE_FIX_2
    assert {p.name: p.stat().st_mtime_ns for p in (tmp_path / "data").iterdir()} == before
    assert not list((tmp_path / "logs").glob("step_*_interrupted_*"))
    assert len(run.review_calls) == 2 and len(final["step_outcomes"]) == N_ENGINEER + 2


def test_before_fix_step_puts_back_removes_and_leaves_equal_files_alone(tmp_path):
    plan, n_done = _stopped_in_second_fix(tmp_path, record_has_the_step=True, half_applied=False)
    stamp = (tmp_path / "data" / "answer.json").stat().st_mtime_ns
    res = review.before_fix_step(tmp_path, plan, n_done + 1)
    # nothing differs but the stopped step's own script, which is not in the copy
    assert res["round"] == 2 and res["restored"] == 0 and res["removed"] == [f"codebase/step_{n_done + 1}.py"]
    assert (tmp_path / "data" / "answer.json").stat().st_mtime_ns == stamp
    (tmp_path / "data" / "answer.json").write_text("{}")
    (tmp_path / "data" / "added.csv").write_text("x\n")
    res = review.before_fix_step(tmp_path, plan, n_done + 1)
    assert res["restored"] == 1 and res["removed"] == ["data/added.csv"]
    assert (tmp_path / "data" / "answer.json").read_text() == AFTER_FIX_1
    assert review.fix_round(plan, N_ENGINEER + 1) == 1 and review.fix_round(plan, N_ENGINEER) == 0


# ── the fix step a run was stopped in is put back in the plan ────────────


def test_a_resume_after_the_last_fulfilled_step_puts_the_fix_step_back_and_runs_it(tmp_path, monkeypatch):
    """The run record from before the insertion (the run this file describes): the caller resumes at the step after
    the last fulfilled one, the report. The fix step of round 2 is put back from the round's record, the outputs are
    made equal to the copy, the step runs, then the report."""
    plan, n_done = _stopped_in_second_fix(tmp_path)
    assert [s.kind for s in plan.sub_tasks].count("review") == 1 and len(plan.sub_tasks) == n_done + 1
    run = _Run(monkeypatch, tmp_path)
    final = run.resume(plan, n_done + 1)
    (fix,) = run.engineer_calls                                   # no fulfilled step ran again
    assert fix["n"] == n_done + 1 and fix["kind"] == "review"
    assert any(FINDING_2["title"] in b for b in fix["bullets"]) and not any(FINDING_1["title"] in b
                                                                             for b in fix["bullets"])
    assert fix["answer"] == AFTER_FIX_1 and fix["data"] == DATA_BEFORE_FIX_2 and fix["own_files"] == []
    assert run.review_calls == []                                 # two rounds were made: none is made again
    assert [r["n"] for r in run.researcher_calls] == [n_done + 2]
    assert [s.kind for s in final["plan"].sub_tasks].count("review") == 2
    assert final["plan"].sub_tasks[-1].sub_task_agent == "researcher" and final["review_rounds_done"] == 2
    saved = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())
    assert saved["n_steps"] == n_done + 2 and saved["all_fulfilled"] and len(saved["outcomes"]) == n_done + 2
    assert json.loads((tmp_path / "logs" / "analysis_status.json").read_text())["status"] == "complete"
    for k in (1, 2):                                              # the round records are kept as they were
        assert json.loads((tmp_path / "logs" / f"review_round_{k}.json").read_text())["verdict"] == "findings"


def test_putting_the_step_back_writes_the_run_record_before_the_step_runs(tmp_path):
    plan, n_done = _stopped_in_second_fix(tmp_path)
    state = {"plan": plan, "work_dir": str(tmp_path), "step_index": n_done + 1, "step_outcomes": _outcomes(n_done),
             "step_summaries": _summaries(plan, n_done)}
    out = review.at_resume(state, _rt())
    assert out["review_rounds_done"] == 2 and out["plan"].sub_tasks[n_done].kind == "review"
    saved = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())
    assert saved["n_steps"] == n_done + 2 and len(saved["outcomes"]) == n_done
    assert review.at_resume({**state, "review_rounds_done": 1}, _rt()) == {}      # a caller that seeds the count


def test_a_fix_step_that_fails_again_is_undone_and_the_report_is_written(tmp_path, monkeypatch):
    plan, n_done = _stopped_in_second_fix(tmp_path)
    run = _Run(monkeypatch, tmp_path, fix_ok=False, fix_writes='{"fit": {"slope": "half"}}')
    final = run.resume(plan, n_done + 1)
    fix = final["step_outcomes"][n_done]
    assert fix["fulfilled"] and fix["review_step_failed"] and fix["review_restore"]["version"] == "pre_review_2"
    assert (tmp_path / "data" / "answer.json").read_text() == AFTER_FIX_1
    assert run.researcher_calls == [{"n": n_done + 2, "answer": AFTER_FIX_1, "data": DATA_BEFORE_FIX_2}]
    rec = json.loads((tmp_path / "logs" / "review_round_2.json").read_text())
    assert rec["after_failed_fix"]["version"] == "pre_review_2"
    assert json.loads((tmp_path / "logs" / "analysis_status.json").read_text())["status"] == "complete"


@pytest.mark.parametrize("case", ["not_applied", "ok", "no_copy", "another_step"])
def test_no_step_is_put_back_for_a_round_that_was_settled_or_has_no_copy(tmp_path, monkeypatch, case):
    plan, n_done = _stopped_in_second_fix(tmp_path, half_applied=False)
    logs = tmp_path / "logs"
    if case == "not_applied":
        _round_record(tmp_path, 2, n_done, "findings", [FINDING_2], not_applied="the outputs hold too many bytes")
    elif case == "ok":
        _round_record(tmp_path, 2, n_done, "ok", [])
    elif case == "no_copy":
        (logs / "pre_review_2" / "list.json").unlink()            # the copy was not whole when the run stopped
    else:
        _round_record(tmp_path, 2, n_done - 1, "findings", [FINDING_2])
    run = _Run(monkeypatch, tmp_path)
    final = run.resume(plan, n_done + 1)
    assert run.engineer_calls == [] and run.review_calls == []
    assert [r["n"] for r in run.researcher_calls] == [n_done + 1] and len(final["plan"].sub_tasks) == n_done + 1
    rec = json.loads((logs / "review_round_2.json").read_text())
    if case == "no_copy":
        assert "no complete copy" in rec["not_applied"] and rec["findings_sent"] == [FINDING_2]
    if case != "another_step":
        assert final["review_rounds_done"] == 2


# ── a fix step without its copy does not run ─────────────────────────────


def test_a_fix_step_whose_copy_is_missing_does_not_run_and_the_run_halts_with_the_reason(tmp_path, monkeypatch):
    plan, n_done = _stopped_in_second_fix(tmp_path, record_has_the_step=True)
    (tmp_path / "logs" / "pre_review_2" / "list.json").unlink()
    half = (tmp_path / "data" / "answer.json").read_text()
    run = _Run(monkeypatch, tmp_path)
    final = run.resume(plan, n_done + 1)
    assert run.engineer_calls == [] and run.researcher_calls == []
    last = final["step_outcomes"][-1]
    assert last["step_number"] == n_done + 1 and not last["fulfilled"] and last["review_copy_missing"]
    assert "did not start" in last["reason"] and "pre_review_2" in last["reason"]
    assert (tmp_path / "data" / "answer.json").read_text() == half               # left as found, and said so
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert status["status"] == "halted" and status["halted_at_step"] == n_done + 1
    assert "pre_review_2" in status["reason"]
    assert (tmp_path / "logs" / f"step_{n_done + 1}_loop_attempt_4.jsonl").is_file()   # nothing was moved either


# ── a review that was due and left no record is made at the resume ───────


def _stopped_before_or_in_review(wd, k):
    """Stopped before review round `k` wrote its record: after the last engineer step (k = 1), or after fix step 1
    (k = 2). (the plan of the run record, the number of its outcomes)"""
    n = N_ENGINEER
    _engineer_outputs(wd)
    plan = _own_plan()
    if k == 2:
        _round_record(wd, 1, n, "findings", [FINDING_1])
        review.backup_outputs(wd, "pre_review_1")
        (wd / "codebase" / f"step_{n + 1}.py").write_text("# fix 1\n")
        (wd / "data" / "answer.json").write_text(AFTER_FIX_1)
        plan = _with_fix(plan, n, [FINDING_1])
    _record(wd, plan, n + k - 1)
    return plan, n + k - 1


@pytest.mark.parametrize("k", [1, 2])
def test_a_review_stopped_before_its_record_is_made_at_the_resume(tmp_path, monkeypatch, k):
    plan, n_done = _stopped_before_or_in_review(tmp_path, k)
    run = _Run(monkeypatch, tmp_path, reviews=[[]])
    final = run.resume(plan, n_done + 1)
    assert len(run.review_calls) == 1 and (run.review_calls[0] is None) == (k == 1)
    assert run.engineer_calls == [] and [r["n"] for r in run.researcher_calls] == [n_done + 1]
    rec = json.loads((tmp_path / "logs" / f"review_round_{k}.json").read_text())
    assert rec["verdict"] == "ok" and rec["after_step"] == n_done and final["review_rounds_done"] == 2


def test_findings_of_a_review_made_at_the_resume_are_checked_before_the_report(tmp_path, monkeypatch):
    plan, n_done = _stopped_before_or_in_review(tmp_path, 2)
    run = _Run(monkeypatch, tmp_path, reviews=[[FINDING_2]])
    final = run.resume(plan, n_done + 1)
    (fix,) = run.engineer_calls
    assert fix["n"] == n_done + 1 and fix["kind"] == "review" and any(FINDING_2["title"] in b for b in fix["bullets"])
    assert [r["n"] for r in run.researcher_calls] == [n_done + 2] and len(run.review_calls) == 1
    assert (tmp_path / "logs" / "pre_review_2" / "list.json").is_file()
    assert [s.kind for s in final["plan"].sub_tasks].count("review") == 2 and not final.get("review_inserted")


@pytest.mark.parametrize("flag", ["review_step_failed", "review_unavailable"])
def test_no_review_is_made_at_the_resume_when_the_earlier_pass_settled_it(tmp_path, monkeypatch, flag):
    plan, n_done = _stopped_before_or_in_review(tmp_path, 2)
    run = _Run(monkeypatch, tmp_path)
    outcomes = _outcomes(n_done)
    outcomes[-1][flag] = True
    final = build_deep_research_graph().invoke(
        {"plan": plan, "work_dir": str(tmp_path), "step_index": n_done + 1, "step_outcomes": outcomes,
         "step_summaries": _summaries(plan, n_done)}, context=ctx(), config={"recursion_limit": 60})
    assert run.review_calls == [] and run.engineer_calls == [] and len(run.researcher_calls) == 1
    assert len(final["step_outcomes"]) == n_done + 1


def test_a_resume_at_an_earlier_step_and_a_run_without_the_review_are_as_before(tmp_path, monkeypatch):
    plan, n_done = _stopped_before_or_in_review(tmp_path, 1)
    state = {"plan": plan, "work_dir": str(tmp_path), "step_index": 2, "step_outcomes": _outcomes(1),
             "step_summaries": _summaries(plan, 1)}
    assert review.at_resume(state, _rt()) == {}                   # engineer steps follow: nothing is due
    late = {**state, "step_index": n_done + 1, "step_outcomes": _outcomes(n_done)}
    assert review.at_resume(late, _rt(PlanContext(main_task="t"))) == {}          # the default context: no review
    assert review.at_resume({**late, "step_outcomes": []}, _rt()) == {}


# ── the restart point and the plan ───────────────────────────────────────


def test_a_step_past_the_plan_says_what_disagrees_and_gives_no_advice_to_plan_again(tmp_path):
    plan = _own_plan()
    n = len(plan.sub_tasks)
    with pytest.raises(ValueError) as err:
        dr.run_step({"plan": plan, "step_index": n + 1, "step_outcomes": _outcomes(n)}, _rt())
    text = str(err.value)
    assert f"cannot start at step {n + 1}" in text and f"this plan has {n} step(s)" in text
    assert f"{n} outcome(s)" in text and "re-plan" not in text


# ── the workflow deadline ────────────────────────────────────────────────


def test_findings_at_the_resume_with_no_time_to_fix_stop_the_run_before_any_step(tmp_path, monkeypatch):
    """The review made at the resume is the node's own: with a workflow deadline that leaves time for the review call
    and none for a fix step, its findings are recorded as not applied, no step starts, and the run ends with the stop
    for resources."""
    from cmbagent_lg.workflow import deadline as D

    monkeypatch.setattr(D, "now", lambda: 1_000_000.0)
    plan, n_done = _stopped_before_or_in_review(tmp_path, 1)
    run = _Run(monkeypatch, tmp_path, reviews=[[FINDING_1]])
    c = ctx(workflow_deadline=1_000_000.0 + 120.0 + 1000.0, code_execution_timeout=1800)
    final = run.resume(plan, n_done + 1, c=c)
    assert len(run.review_calls) == 1 and run.engineer_calls == [] and run.researcher_calls == []
    assert final["deadline_review_unapplied"]["round"] == 1 and final["deadline_stop"]["status"] == "deadline"
    assert len(final["step_outcomes"]) == n_done and len(final["plan"].sub_tasks) == n_done + 1
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert status["status"] == "needs_resources" and status["needs_resources"]["limit"] == "workflow_deadline"
    assert json.loads((tmp_path / "logs" / "review_round_1.json").read_text())["not_applied"] == \
        "review findings, no time to fix"


# ── a restart at an earlier step of a plan that holds a fix step ─────────


class _Rerun(_Run):
    """Engineer steps of the plan write new outputs when they run again."""

    def engineer(self, inp, context=None):
        n, step = inp["step_number"], inp["step"]
        if step.kind != "review":
            (self.wd / "data" / f"part_{n}.csv").write_text(f"k,v\nsecond pass,{n}\n")
            (self.wd / "data" / f"only_in_the_second_pass_{n}.csv").write_text("x\n")
            (self.wd / "data" / "answer.json").write_text(json.dumps({"second_pass_step": n}))
        return super().engineer(inp, context)


def _finished_run_with_one_fix(wd):
    """A run that ended: the engineer steps, review 1 with a finding, its fix step, review 2 ok, the report. (its
    plan)"""
    n = N_ENGINEER
    _engineer_outputs(wd)
    _round_record(wd, 1, n, "findings", [FINDING_1])
    review.backup_outputs(wd, "pre_review_1")
    (wd / "codebase" / f"step_{n + 1}.py").write_text("# fix 1\n")
    (wd / "logs" / f"step_{n + 1}_loop_attempt_1.jsonl").write_text("{}")
    (wd / "data" / "answer.json").write_text(AFTER_FIX_1)
    plan = _with_fix(_own_plan(), n, [FINDING_1])
    _round_record(wd, 2, n + 1, "ok", [])
    _record(wd, plan, n + 2)
    return plan


@pytest.mark.parametrize("records_left", [True, False])
def test_a_restart_before_a_fix_step_keeps_the_outputs_of_the_steps_that_run_again(tmp_path, monkeypatch,
                                                                                  records_left):
    """The plan of a finished run holds the fix step of its review. Restarted at step 2, steps 2 and 3 write new
    outputs; restored from the earlier pass's copy before the old fix step, they were replaced by the first pass's.
    The old fix step leaves the plan, its copy and the records are set aside, and the review is made again."""
    plan = _finished_run_with_one_fix(tmp_path)
    logs = tmp_path / "logs"
    if not records_left:                     # a caller that moved the round records of the steps that run again
        for k in (1, 2):
            (logs / f"review_round_{k}.json").unlink()
    run = _Rerun(monkeypatch, tmp_path, reviews=[[]])
    final = run.resume(plan, 2)
    assert [(c["n"], c["kind"]) for c in run.engineer_calls] == [(2, None), (3, None)]     # no fix step of the old pass
    (report,) = run.researcher_calls
    assert report["n"] == N_ENGINEER + 1 and report["answer"] == json.dumps({"second_pass_step": 3})
    assert "only_in_the_second_pass_2.csv" in report["data"]
    assert (tmp_path / "data" / "part_2.csv").read_text() == "k,v\nsecond pass,2\n"
    assert len(run.review_calls) == 1 and run.review_calls[0] is None       # made once, as a first round
    assert [s.kind for s in final["plan"].sub_tasks].count("review") == 0
    saved = json.loads((logs / "deep_research_run.json").read_text())
    assert saved["n_steps"] == N_ENGINEER + 1 and saved["all_fulfilled"]
    (aside,) = logs.glob("earlier_run_*")
    assert (aside / "pre_review_1" / "list.json").is_file() and not (logs / "pre_review_1").exists()
    assert (aside / "review_round_1.json").is_file() == records_left
    assert json.loads((logs / "review_round_1.json").read_text())["verdict"] == "ok"        # this pass's review
    assert not (logs / "review_round_2.json").exists()


def test_the_review_made_again_after_such_a_restart_has_its_own_fix_step_and_copy(tmp_path, monkeypatch):
    plan = _finished_run_with_one_fix(tmp_path)
    run = _Rerun(monkeypatch, tmp_path, reviews=[[FINDING_2], []])
    final = run.resume(plan, 2)
    assert [(c["n"], c["kind"]) for c in run.engineer_calls] == [(2, None), (3, None), (4, "review")]
    fix = run.engineer_calls[-1]
    assert any(FINDING_2["title"] in b for b in fix["bullets"]) and not any(FINDING_1["title"] in b
                                                                             for b in fix["bullets"])
    assert fix["answer"] == json.dumps({"second_pass_step": 3}) and "only_in_the_second_pass_2.csv" in fix["data"]
    assert fix["own_files"] == []                                 # the old fix step's files under number 4 are aside
    assert list((tmp_path / "logs").glob("step_4_interrupted_*/step_4_loop_attempt_1.jsonl"))
    rec = json.loads((tmp_path / "logs" / "review_round_1.json").read_text())
    assert rec["outputs_copy"] == {"name": "pre_review_1", "files": rec["outputs_copy"]["files"]}
    listed = json.loads((tmp_path / "logs" / "pre_review_1" / "list.json").read_text())
    assert "data/only_in_the_second_pass_3.csv" in listed and len(run.review_calls) == 2
    assert [s.kind for s in final["plan"].sub_tasks].count("review") == 1 and final["review_rounds_done"] == 2


def test_a_fix_step_inserted_in_this_invoke_starts_clean_under_a_number_another_step_held(tmp_path, monkeypatch):
    """An earlier pass had no fix step, and its report was step 4. Restarted at step 3, the review made after it
    finds something: the fix step is step 4, and what the old report left under that number is not its own."""
    _engineer_outputs(tmp_path)
    plan = _own_plan()
    _round_record(tmp_path, 1, N_ENGINEER, "ok", [])
    _record(tmp_path, plan, N_ENGINEER + 1)
    n = N_ENGINEER + 1
    (tmp_path / "logs" / f"step_{n}_final_run.json").write_text("{}")
    (tmp_path / "codebase" / f"step_{n}.py").write_text("# of the report step of the earlier pass\n")
    run = _Run(monkeypatch, tmp_path, reviews=[[FINDING_1], []])
    final = run.resume(plan, N_ENGINEER)
    assert [(c["n"], c["kind"]) for c in run.engineer_calls] == [(N_ENGINEER, None), (n, "review")]
    assert run.engineer_calls[1]["own_files"] == [f"step_{n}.py"]            # in the copy the review took: put back
    (aside,) = (tmp_path / "logs").glob(f"step_{n}_interrupted_*")
    assert (aside / f"step_{n}_final_run.json").is_file() and (aside / "codebase" / f"step_{n}.py").is_file()
    assert all(o["fulfilled"] for o in final["step_outcomes"]) and len(run.review_calls) == 2


def test_a_restart_at_a_fix_step_runs_it_from_its_copy_and_drops_the_one_after_it(tmp_path, monkeypatch):
    """Two fix steps in the plan, restarted at the first: it starts from its own copy; the second, whose findings
    were raised on what the first left then, leaves the plan and round 2 is made again."""
    plan, n_done = _stopped_in_second_fix(tmp_path, record_has_the_step=True)
    first = N_ENGINEER + 1
    run = _Run(monkeypatch, tmp_path, fix_writes='{"fit": {"slope": 1.3}, "n": 3}', reviews=[[]])
    final = run.resume(plan, first)
    (fix,) = run.engineer_calls
    assert fix["n"] == first and fix["answer"] == ANSWER and any(FINDING_1["title"] in b for b in fix["bullets"])
    assert len(run.review_calls) == 1 and run.review_calls[0]["findings"] == [FINDING_1]   # round 2, after a fix
    assert [s.kind for s in final["plan"].sub_tasks].count("review") == 1
    assert run.researcher_calls[0]["n"] == first + 1
    logs = tmp_path / "logs"
    assert (logs / "pre_review_1" / "list.json").is_file() and not (logs / "pre_review_2").exists()
    assert json.loads((logs / "review_round_2.json").read_text())["verdict"] == "ok"
    assert [p.name for a in logs.glob("earlier_run_*") for p in sorted(a.iterdir())] == [
        "pre_review_2", "review_round_2.json"]


def test_a_fix_step_the_state_does_not_name_runs_on_the_outputs_as_they_are(tmp_path):
    """Defence in depth: `at_start` takes such steps out of the plan. One that is reached all the same is not given
    a copy this pass did not take."""
    plan = _finished_run_with_one_fix(tmp_path)
    (tmp_path / "data" / "answer.json").write_text('{"this pass": 1}')
    state = {"plan": plan, "work_dir": str(tmp_path), "step_index": N_ENGINEER + 1}
    step = plan.sub_tasks[N_ENGINEER]
    assert dr._start_fix_step(state, _rt(), plan, step, N_ENGINEER + 1) is None
    assert (tmp_path / "data" / "answer.json").read_text() == '{"this pass": 1}'
    assert (tmp_path / "logs" / f"step_{N_ENGINEER + 1}_loop_attempt_1.jsonl").is_file()      # nothing moved
    assert dr._start_fix_step({**state, "fix_copy_round": 1}, _rt(), plan, step, N_ENGINEER + 1) is None
    assert (tmp_path / "data" / "answer.json").read_text() == ANSWER                          # named: from its copy


def test_what_an_invoke_keeps_of_the_reviews_and_what_it_sets_aside_when_it_starts(tmp_path):
    """Started at the report after one fix step: the round whose fix step the plan holds and the round due next,
    with findings to apply, keep their record and copy (the run this file describes). A copy without such a record
    is no round's of this pass."""
    plan, n_done = _stopped_in_second_fix(tmp_path)
    logs = tmp_path / "logs"
    review.backup_outputs(tmp_path, "pre_review_3")                         # no record: an earlier pass's
    state = {"plan": plan, "work_dir": str(tmp_path), "step_index": n_done + 1, "step_outcomes": _outcomes(n_done),
             "step_summaries": _summaries(plan, n_done), "review_rounds_done": 2}
    assert review.at_start(state, _rt()) == {}
    assert sorted(p.name for p in logs.glob("pre_review_*")) == ["pre_review_1", "pre_review_2"]
    assert sorted(p.name for p in logs.glob("review_round_*.json")) == ["review_round_1.json", "review_round_2.json"]
    (aside,) = logs.glob("earlier_run_*")
    assert [p.name for p in aside.iterdir()] == ["pre_review_3"]
    # the round due next had nothing to apply: its copy, if one is there, is not one a fix step will start from
    _round_record(tmp_path, 2, n_done, "ok", [])
    assert review.at_start(state, _rt()) == {}
    assert sorted(p.name for p in logs.glob("pre_review_*")) == ["pre_review_1"]
    assert (logs / "review_round_2.json").is_file()
    # started at the fix step of round 1: round 1 stays, the review made after that step does not
    assert review.at_start({**state, "step_index": N_ENGINEER + 1, "step_outcomes": _outcomes(N_ENGINEER)},
                           _rt()) == {"fix_copy_round": 1}
    assert sorted(p.name for p in logs.glob("review_round_*.json")) == ["review_round_1.json"]
    assert (logs / "pre_review_1" / "list.json").is_file()


# ── the copy of a round is that round's ──────────────────────────────────


def test_a_copy_replaces_what_an_earlier_pass_left_under_its_name(tmp_path, monkeypatch):
    _engineer_outputs(tmp_path)
    (tmp_path / "data" / "of_the_earlier_pass.csv").write_text("x\n")
    assert review.backup_outputs(tmp_path, "pre_review_1") == {"files": 8}
    (tmp_path / "data" / "of_the_earlier_pass.csv").unlink()
    assert review.backup_outputs(tmp_path, "pre_review_1") == {"files": 7}
    copy = tmp_path / "logs" / "pre_review_1"
    assert not (copy / "files" / "data" / "of_the_earlier_pass.csv").exists()
    # stopped half way: no list of an earlier copy says the new one is whole
    real, seen = review.shutil.copy2, []

    def stops(src, dst, *a, **k):
        seen.append(src)
        if len(seen) == 3:
            raise KeyboardInterrupt()
        return real(src, dst, *a, **k)
    monkeypatch.setattr(review.shutil, "copy2", stops)
    with pytest.raises(KeyboardInterrupt):
        review.backup_outputs(tmp_path, "pre_review_1")
    assert copy.is_dir() and not (copy / "list.json").exists()
    from cmbagent_lg.workflow import fix_guard
    assert fix_guard.copies(tmp_path) == []


def test_copy_of_round_tells_the_rounds_copy_from_another(tmp_path):
    _engineer_outputs(tmp_path)
    n, logs = N_ENGINEER, tmp_path / "logs"
    assert review.copy_of_round(tmp_path, 1, n)[0] == "none"
    review.backup_outputs(tmp_path, "pre_review_1")
    kind, why = review.copy_of_round(tmp_path, 1, n)
    assert kind == "other" and "review_round_1.json is missing" in why
    _round_record(tmp_path, 1, n, "findings", [FINDING_1])           # written after the copy: the copy is not its own
    kind, why = review.copy_of_round(tmp_path, 1, n)
    assert kind == "other" and "is older than" in why
    assert review.copy_of_round(tmp_path, 1, n - 1)[0] == "other"    # a review after another step
    _round_record(tmp_path, 1, n, "findings", [FINDING_1], outputs_copy={"name": "pre_review_1", "files": 7})
    assert review.copy_of_round(tmp_path, 1, n) is None              # the round noted its copy
    _round_record(tmp_path, 1, n, "findings", [FINDING_1], after_failed_fix={"version": "pre_review_1"})
    assert review.copy_of_round(tmp_path, 1, n) is None              # the fix step ran from it, then wrote the record
    _round_record(tmp_path, 1, n, "findings", [FINDING_1])
    review.backup_outputs(tmp_path, "pre_review_1")                  # a record from before the note, then its copy
    assert review.copy_of_round(tmp_path, 1, n) is None
    (logs / "pre_review_1" / "list.json").unlink()
    assert review.copy_of_round(tmp_path, 1, n)[0] == "none"


def _stopped_between_the_record_and_the_copy(wd):
    """An earlier pass left `pre_review_1`. In this pass the last engineer step ran again, review 1 wrote its record
    with a finding, and the process was stopped before the copy was taken. (the plan)"""
    _engineer_outputs(wd)
    (wd / "data" / "answer.json").write_text('{"of the earlier pass": true}')
    review.backup_outputs(wd, "pre_review_1")
    then = os.stat(wd / "logs" / "pre_review_1" / "list.json").st_mtime - 3600
    os.utime(wd / "logs" / "pre_review_1" / "list.json", (then, then))
    (wd / "data" / "answer.json").write_text(ANSWER)
    (wd / "data" / "new_in_this_pass.csv").write_text("x\n")
    plan = _own_plan()
    _round_record(wd, 1, N_ENGINEER, "findings", [FINDING_1])
    _record(wd, plan, N_ENGINEER)
    return plan


def test_a_copy_older_than_the_rounds_record_is_not_restored_and_no_step_starts(tmp_path, monkeypatch):
    plan = _stopped_between_the_record_and_the_copy(tmp_path)
    run = _Run(monkeypatch, tmp_path)
    final = run.resume(plan, N_ENGINEER + 1)
    assert run.engineer_calls == [] and run.researcher_calls == [] and run.review_calls == []
    assert (tmp_path / "data" / "answer.json").read_text() == ANSWER             # this pass's outputs, untouched
    assert (tmp_path / "data" / "new_in_this_pass.csv").is_file()
    last = final["step_outcomes"][-1]
    assert not last["fulfilled"] and last["review_resume_failed"] and last["step_number"] == N_ENGINEER + 1
    assert "is older than logs/review_round_1.json" in last["reason"]
    assert "remove logs/pre_review_1/" in last["reason"] and "list.json to now" in last["reason"]
    assert len(final["plan"].sub_tasks) == N_ENGINEER + 1
    status = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())
    assert status["status"] == "halted" and status["halted_at_step"] == N_ENGINEER + 1


@pytest.mark.parametrize("remedy", ["remove the copy", "set its time"])
def test_each_remedy_named_for_such_a_copy_resumes_the_run(tmp_path, monkeypatch, remedy):
    plan = _stopped_between_the_record_and_the_copy(tmp_path)
    copy = tmp_path / "logs" / "pre_review_1"
    if remedy == "remove the copy":
        import shutil
        shutil.rmtree(copy)
    else:
        os.utime(copy / "list.json")
    run = _Run(monkeypatch, tmp_path, reviews=[[]])
    final = run.resume(plan, N_ENGINEER + 1)
    rec = json.loads((tmp_path / "logs" / "review_round_1.json").read_text())
    if remedy == "remove the copy":             # the findings are recorded and not applied; the report is written
        assert run.engineer_calls == [] and "no complete copy" in rec["not_applied"]
        assert run.researcher_calls[0]["answer"] == ANSWER and "new_in_this_pass.csv" in run.researcher_calls[0]["data"]
    else:                                       # the step runs from the copy the operator vouched for
        (fix,) = run.engineer_calls
        assert fix["kind"] == "review" and fix["answer"] == '{"of the earlier pass": true}'
    assert all(o["fulfilled"] for o in final["step_outcomes"])


def test_a_fix_step_does_not_start_from_a_copy_without_its_rounds_record_and_nothing_is_put_back(tmp_path,
                                                                                               monkeypatch):
    """Resumed at a fix step whose round left a whole copy and no record: the step does not start, and the review
    node, which undoes a fix step that failed, does not put that copy back either."""
    plan, n_done = _stopped_in_second_fix(tmp_path, record_has_the_step=True)
    (tmp_path / "logs" / "review_round_2.json").unlink()
    half = (tmp_path / "data" / "answer.json").read_text()
    run = _Run(monkeypatch, tmp_path)
    final = run.resume(plan, n_done + 1)
    assert run.engineer_calls == [] and run.researcher_calls == []
    last = final["step_outcomes"][-1]
    assert last["review_copy_missing"] and not last["fulfilled"] and "review_restore" not in last
    assert "review_round_2.json is missing" in last["reason"]
    assert (tmp_path / "data" / "answer.json").read_text() == half
    assert (tmp_path / "data" / "from_the_stopped_fix.csv").is_file()
    assert (tmp_path / "logs" / f"step_{n_done + 1}_loop_attempt_4.jsonl").is_file()


# ── an error while the review is settled at a resume ─────────────────────


def test_a_fix_step_that_cannot_be_put_back_halts_the_run_instead_of_the_report(tmp_path, monkeypatch):
    """The round's record has findings the fix step cannot be built from, and its copy exists: the stopped fix step
    may have left a half-applied fix, so the report is not written on it."""
    plan, n_done = _stopped_in_second_fix(tmp_path)
    path = tmp_path / "logs" / "review_round_2.json"
    stamp = os.stat(path)
    rec = json.loads(path.read_text())
    rec["findings_sent"] = ["a finding that is not an object"]
    path.write_text(json.dumps(rec))
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    half = (tmp_path / "data" / "answer.json").read_text()
    run = _Run(monkeypatch, tmp_path)
    final = run.resume(plan, n_done + 1)
    assert run.engineer_calls == [] and run.researcher_calls == []
    last = final["step_outcomes"][-1]
    assert last["step_number"] == n_done + 1 and not last["fulfilled"] and last["review_resume_failed"]
    assert "could not be put back" in last["reason"] and "half-applied" in last["reason"]
    assert (tmp_path / "data" / "answer.json").read_text() == half
    assert json.loads((tmp_path / "logs" / "analysis_status.json").read_text())["status"] == "halted"


def test_an_error_at_the_resume_with_no_copy_of_the_round_due_lets_the_run_go_on(tmp_path, monkeypatch):
    """No record and no copy of the round due: no fix step can have started, so an error in the settling is not a
    reason to stop the run."""
    plan, n_done = _stopped_before_or_in_review(tmp_path, 1)
    run = _Run(monkeypatch, tmp_path)
    monkeypatch.setattr(review, "_at_resume", lambda state, runtime: 1 / 0)
    final = run.resume(plan, n_done + 1)
    assert [r["n"] for r in run.researcher_calls] == [n_done + 1] and all(o["fulfilled"] for o in final["step_outcomes"])


# ── the review made at a resume and the workflow deadline ────────────────


def test_a_review_at_the_resume_that_used_the_time_left_is_followed_by_the_stop_not_by_a_step(tmp_path, monkeypatch):
    """In a run that is not stopped, the deadline's gate stands between the review and the next step. The review made
    at the resume runs inside the first step: the gate is applied after it."""
    from cmbagent_lg.workflow import deadline as D

    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(D, "now", lambda: clock["t"])
    plan, n_done = _stopped_before_or_in_review(tmp_path, 1)
    run = _Run(monkeypatch, tmp_path, reviews=[[FINDING_1]])
    answer = run.reviewer

    def slow(*a, **k):
        clock["t"] += 9000.0
        return answer(*a, **k)
    monkeypatch.setattr(review, "review_once", slow)
    c = ctx(workflow_deadline=1_000_000.0 + 9000.0, code_execution_timeout=600, review_call_timeout_s=600)
    final = run.resume(plan, n_done + 1, c=c)
    assert len(run.review_calls) == 1 and run.engineer_calls == [] and run.researcher_calls == []
    assert final["deadline_stop"]["status"] == "deadline" and len(final["step_outcomes"]) == n_done
    assert final["plan"].sub_tasks[n_done].kind == "review"       # inserted, in the run record, and not started
    saved = json.loads((tmp_path / "logs" / "deep_research_run.json").read_text())
    assert saved["n_steps"] == n_done + 2 and len(saved["outcomes"]) == n_done


def test_no_review_is_announced_after_a_step_the_deadline_cut(tmp_path, monkeypatch, capsys):
    plan, n_done = _stopped_before_or_in_review(tmp_path, 1)
    run = _Run(monkeypatch, tmp_path)
    outcomes = _outcomes(n_done)
    outcomes[-1]["deadline_cut"] = {"why": "workflow deadline", "kept": True}
    state = {"plan": plan, "work_dir": str(tmp_path), "step_index": n_done + 1, "step_outcomes": outcomes,
             "step_summaries": _summaries(plan, n_done)}
    assert review.at_resume(state, _rt()) == {}
    build_deep_research_graph().invoke(state, context=ctx(), config={"recursion_limit": 60})
    assert run.review_calls == [] and "it is made now" not in capsys.readouterr().err
    assert not (tmp_path / "logs" / "review_round_1.json").exists()


# ── what the first step of an invoke settles, and only it ────────────────


def test_a_resume_at_an_earlier_step_makes_the_review_once_after_the_last_engineer_step(tmp_path, monkeypatch):
    """The settling is the first step's: the steps after it in the same invoke do not make the review as well."""
    _engineer_outputs(tmp_path, upto=1)
    plan = _own_plan()
    _record(tmp_path, plan, 1)
    run = _Run(monkeypatch, tmp_path, reviews=[[], []])
    final = run.resume(plan, 2)
    assert [(c["n"], c["kind"]) for c in run.engineer_calls] == [(2, None), (3, None)]
    assert len(run.review_calls) == 1 and final["resume_settled"] and len(run.researcher_calls) == 1


def test_round_two_follows_a_first_fix_step_that_was_put_back(tmp_path, monkeypatch):
    """A record from before the insertion was written to the run record, stopped inside fix step 1: the step is put
    back and run, and the round that follows a fix step is made."""
    _engineer_outputs(tmp_path)
    n = N_ENGINEER
    _round_record(tmp_path, 1, n, "findings", [FINDING_1])
    review.backup_outputs(tmp_path, "pre_review_1")
    plan = _own_plan()
    _record(tmp_path, plan, n)
    _stopped_fix_step_files(tmp_path, n + 1)
    run = _Run(monkeypatch, tmp_path, reviews=[[]])
    final = run.resume(plan, n + 1)
    (fix,) = run.engineer_calls
    assert (fix["n"], fix["kind"], fix["answer"]) == (n + 1, "review", ANSWER)
    assert len(run.review_calls) == 1 and run.review_calls[0]["findings"] == [FINDING_1]
    rec = json.loads((tmp_path / "logs" / "review_round_2.json").read_text())
    assert rec["after_step"] == n + 1 and rec["verdict"] == "ok" and final["review_rounds_done"] == 2
    assert [r["n"] for r in run.researcher_calls] == [n + 2]


def test_no_review_is_due_when_the_last_outcome_given_is_not_that_of_the_step_before(tmp_path, monkeypatch):
    plan, n_done = _stopped_before_or_in_review(tmp_path, 1)
    run = _Run(monkeypatch, tmp_path)
    outcomes = _outcomes(n_done - 1) + [{"step_number": n_done - 1, "fulfilled": True}]
    state = {"plan": plan, "work_dir": str(tmp_path), "step_index": n_done + 1, "step_outcomes": outcomes,
             "step_summaries": _summaries(plan, n_done)}
    assert review.at_resume(state, _rt()) == {} and run.review_calls == []
    run.reviews.append([])
    made = review.at_resume({**state, "step_outcomes": _outcomes(n_done)}, _rt())     # the outcome of that step
    assert made["resume_review_made"] and made["review_rounds_done"] == 2 and len(run.review_calls) == 1


def test_what_is_moved_aside_before_a_fix_step_and_what_stays(tmp_path):
    n = 5
    logs, cb = tmp_path / "logs", tmp_path / "codebase"
    for d in (logs, cb, logs / f"step_{n}_try_1", logs / f"step_{n}_interrupted_20000101-000000",
              logs / f"step_{n}_scratch", logs / f"step_{n}_loop_outputs"):
        d.mkdir(parents=True, exist_ok=True)
    moved = [logs / f"step_{n}_loop_attempt_1.jsonl", logs / f"step_{n}_final_run.json", cb / f"step_{n}.py",
             cb / f"step_{n}.log", cb / f"step_{n}_failure_1.py", cb / f"step_{n}_bounced_1.py"]
    stays = [logs / f"step_{n}0_final_run.json", logs / f"step_{n - 1}_final_run.json", cb / f"step_{n - 1}.py",
             cb / f"step_{n}_try_1.py", cb / f"step_{n}0.py"]
    for p in moved + stays:
        p.write_text("x")
    assert dr._set_aside_interrupted(tmp_path, n) == len(moved) + 1          # and the loop outputs directory
    (dest,) = [p for p in logs.glob(f"step_{n}_interrupted_*") if not p.name.endswith("000000")]
    assert all(not p.exists() for p in moved) and all(p.exists() for p in stays)
    assert (dest / f"step_{n}_loop_attempt_1.jsonl").is_file() and (dest / "codebase" / f"step_{n}.py").is_file()
    assert (dest / f"step_{n}_loop_outputs").is_dir()
    for kept in ("try_1", "interrupted_20000101-000000", "scratch"):
        assert (logs / f"step_{n}_{kept}").is_dir()
    assert dr._set_aside_interrupted(tmp_path, n) == 0                       # nothing left under the number
