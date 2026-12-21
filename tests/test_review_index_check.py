"""An index check in the independent reviewer's checklist and in the step evaluator's rules.

One bug class passed both in several benchmark runs: an array indexed by a quantity other than position (its first
entry stands for a value other than 0), or by positions found in a subset, and an index taken from that offset or
subset used on another array or offset. The reviewer's checklist gains item 8 and the step evaluator one rule; the
rest of both prompts is unchanged. A generic reproducer shows that the review of a run holding such a bug is asked to
make the check, with the lines at fault in its prompt; the model is scripted, so no model is called.

    PYTHONPATH=. python -m pytest tests/test_review_index_check.py
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug.prompts import STEP_EVALUATOR_YAML
from cmbagent_lg.workflow import review
from cmbagent_lg.workflow.router import WORKFLOW_YAML

REPO = Path(__file__).resolve().parents[1]
BASE = "e1289b7"
ITEM = ("8. Indices into arrays. Where an array is indexed by a quantity other than position (its first entry stands "
        "for\n   a value other than 0), or by positions found in a subset, a filtered or a sorted copy, check that every "
        "index\n   used refers to the same array and offset it was computed on: that index 0 is the quantity's first "
        "value, and\n   that positions found in a subset are mapped back before they index the full array.\n")
RULE = ("- Where the code indexes an array by a quantity other than position (its\n  first entry stands for a value "
        "other than 0), or by positions found in a\n  subset, a filtered or a sorted copy, check that each index refers "
        "to the\n  same array and offset it was computed on (index 0 is the quantity's first\n  value; positions found "
        "in a subset are mapped back before they index the\n  full array). An index taken from another array or offset "
        "gives a wrong\n  result.\n")


def _before(path: str, key: str):
    """`key` of the template at the base commit, when this clone has it."""
    r = subprocess.run(["git", "-C", str(REPO), "show", f"{BASE}:{path}"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"commit {BASE} is not in this clone: the templates of before cannot be read")
    return yaml.safe_load(r.stdout)[key]


def test_the_reviewers_checklist_gains_item_8_and_nothing_else():
    now = WORKFLOW_YAML["review"]
    assert now.count(ITEM) == 1
    assert now.replace(ITEM, "", 1) == _before("cmbagent_lg/workflow/templates/workflow.yaml", "review")
    for k, v in WORKFLOW_YAML.items():
        if k != "review":
            assert v == _before("cmbagent_lg/workflow/templates/workflow.yaml", k), k


def test_the_step_evaluator_gains_one_rule_and_nothing_else():
    now = STEP_EVALUATOR_YAML["instructions"]
    assert now.count(RULE) == 1
    assert now.replace(RULE, "", 1) == _before("cmbagent_lg/self_debug/templates/step_evaluator.yaml", "instructions")


OFFSET_BUG = '''import json
import numpy as np

BANDS = [(200, 250), (250, 500), (500, 1000)]


def band_means(values):
    out = {}
    for lo, hi in BANDS:
        out[f"{lo}-{hi}"] = float(np.mean(values[lo:hi]))
    return out


if __name__ == "__main__":
    xs = np.arange(200, 3000)
    values = 1.0 / xs
    json.dump(band_means(values), open("answer.json", "w"))
    print("saved answer.json")
'''


def test_the_review_of_an_offset_bug_is_asked_to_check_it(tmp_path, monkeypatch):
    import cmbagent_lg.llms as llms

    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "step_1.py").write_text(OFFSET_BUG)
    (tmp_path / "answer.json").write_text('{"200-250": 0.001}')
    seen = []

    class Fake:
        def invoke(self, messages, config=None):
            seen.append(messages[0].content)
            return AIMessage('ok\n```json\n{"verdict": "ok", "findings": []}\n```',
                             response_metadata={"finish_reason": "stop"})

    monkeypatch.setattr(llms, "chat_model", lambda *a, **k: Fake())
    ctx = PlanContext(main_task="Average the values over the bands [200, 250), [250, 500) and [500, 1000) of x.",
                      workflow="single", engineer_mode="loop", review_model="fake", review_fallback_model="fake")
    rec = review.review_once(tmp_path, ctx)
    assert rec["verdict"] == "ok" and len(seen) == 1
    assert ITEM in seen[0] and "xs = np.arange(200, 3000)" in seen[0] and "values[lo:hi]" in seen[0]
