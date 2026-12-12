"""The claim audit policy of the workflow layer (`claim_audit_fresh_round`, None: on with the layer).

A fleet run's first step failed on an unsupported claim its second and last audit charged for the first time: the
writer never had a round to fix it, and the claim was "absent" because grounding read the section anchor `#4.3.p2`
as the quantity 4.3. With the policy:
- when every unsupported hard claim left is new, the writer gets one more round past `max_claim_audit_attempts`,
  bounded by the step's attempts;
- the step fails only for an absent claim that survived a revision (charged by an earlier audit);
- section anchors and arXiv identifiers are not quantities.
Off (no workflow layer), the audit of before (`tests/test_grounding.py`). No model is called.

    PYTHONPATH=. python -m pytest tests/test_claim_audit_fresh_round.py
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.researcher import claim_auditor as CA
from cmbagent_lg.researcher import grounding as G

from test_grounding import _FakeLLM, _audit, _run_audits, ctx, make_workspace  # noqa: E402


def _nums(statement, skip):
    token = G.SKIP_REFERENCES.set(skip)
    try:
        return [n.text for n in G.extract_claim_numbers(statement)]
    finally:
        G.SKIP_REFERENCES.reset(token)


def test_anchors_and_arxiv_ids_are_not_quantities_with_the_policy():
    s = ("The test (`#4.3.p2`, `#tab1` caption, §2.1) of arXiv:2405.12345v2 and astro-ph/0601234 "
         "(arxiv.org/abs/2311.01234) gives 0.49 at 12.5 per cent; see also 2401.04567.")
    assert _nums(s, True) == ["0.49", "12.5"]
    before = _nums(s, False)
    assert "4.3" in before and "2311.01234" in before and "0601234" in before and "0.49" in before


def test_ordinary_numbers_are_kept():
    for s, want in (("R2 = 0.9973 and 1,234,567 counts", ["0.9973", "1,234,567"]),
                    ("a ratio of 3.5e-4 at 1510.5 K", ["3.5e-4", "1510.5"])):
        assert _nums(s, True) == want


def test_policy_follows_the_layer():
    assert CA.fresh_round_policy(ctx()) is False
    assert CA.fresh_round_policy(ctx(workflow="staged")) is True
    assert CA.fresh_round_policy(ctx(engineer_mode="loop")) is True
    assert CA.fresh_round_policy(ctx(workflow="staged", claim_audit_fresh_round=False)) is False
    assert CA.fresh_round_policy(ctx(claim_audit_fresh_round=True)) is True


def test_a_new_claim_at_the_cap_gets_one_more_round(tmp_path, monkeypatch):
    wd = make_workspace(tmp_path)
    fake = _FakeLLM(_audit(("zpve R2 = 0.4444", "nowhere")),             # charged, revised
                    _audit(("homo R2 = 0.5555", "nowhere")),             # a NEW claim at the cap: one more round
                    _audit())                                            # clean
    monkeypatch.setattr(CA, "_auditor", lambda c: fake)
    outs, routes, state = _run_audits(wd, "zpve R2 = 0.4444", [], ctx(workflow="staged", max_n_attempts=5))
    assert routes == ["react_researcher", "react_researcher", "__end__"]
    assert outs[1]["claim_audit_extended"] is True and outs[1]["claim_audit_failed"] is False
    assert outs[2]["claim_audit_failed"] is False


def test_without_the_policy_the_new_claim_at_the_cap_fails_the_step(tmp_path, monkeypatch):
    wd = make_workspace(tmp_path)
    fake = _FakeLLM(_audit(("zpve R2 = 0.4444", "nowhere")), _audit(("homo R2 = 0.5555", "nowhere")))
    monkeypatch.setattr(CA, "_auditor", lambda c: fake)
    outs, routes, state = _run_audits(wd, "zpve R2 = 0.4444", [], ctx(max_n_attempts=5))
    assert routes == ["react_researcher", "__end__"]
    assert outs[1]["claim_audit_failed"] is True and not outs[1]["claim_audit_extended"]


def test_a_claim_that_survives_a_revision_fails_the_step(tmp_path, monkeypatch):
    wd = make_workspace(tmp_path)
    fake = _FakeLLM(_audit(("zpve R2 = 0.4444", "nowhere")), _audit(("zpve R2 = 0.4444", "still nowhere")))
    monkeypatch.setattr(CA, "_auditor", lambda c: fake)
    outs, routes, state = _run_audits(wd, "zpve R2 = 0.4444", [], ctx(workflow="staged", max_n_attempts=5))
    assert routes == ["react_researcher", "__end__"]
    assert outs[1]["claim_audit_failed"] is True and not outs[1]["claim_audit_extended"]
    assert "## UNVERIFIED CLAIMS" in outs[1]["current_report"]


def test_the_extra_rounds_are_bounded_by_the_steps_attempts(tmp_path, monkeypatch):
    wd = make_workspace(tmp_path)
    fake = _FakeLLM(*[_audit((f"zpve R2 = 0.{4441 + i}", "nowhere")) for i in range(8)])
    monkeypatch.setattr(CA, "_auditor", lambda c: fake)
    outs, routes, state = _run_audits(wd, "zpve R2 = 0.4441", [], ctx(workflow="staged", max_n_attempts=4))
    assert routes[-1] == "__end__" and len(routes) == 4          # attempts 1..4, then no round is left
    # the last claim was new when no round was left: flagged and annotated, the step is not failed
    assert outs[-1]["claim_audit_failed"] is False
    assert outs[-1]["current_claim_audit"].hard() and "## UNVERIFIED CLAIMS" in outs[-1]["current_report"]


def test_an_anchor_no_longer_makes_a_claim_absent(tmp_path, monkeypatch):
    wd = make_workspace(tmp_path)
    claim = "The fit gives zpve R2 = 0.9973 (`#4.3.p2`)."
    fake = _FakeLLM(_audit((claim, "the section is not in the run")))
    monkeypatch.setattr(CA, "_auditor", lambda c: fake)
    out = CA.claim_auditor({"step": __import__("test_grounding").step(), "step_number": 1, "work_dir": str(wd),
                            "attempts": 1, "current_report": claim, "step_feedback_history": [],
                            "claim_audit_attempts": 0, "claim_audits_logged": 0},
                           __import__("test_grounding").rt(ctx(workflow="staged")))
    c = out["current_claim_audit"].claims[0]
    assert c.verdict != "unsupported_hard"                       # 0.9973 is in the run's log; 4.3 is not a number
    assert G.SKIP_REFERENCES.get() is False                      # reset after the node
