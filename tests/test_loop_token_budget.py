"""The loop's token budget net of cache reads, and its hard ceiling on model calls.

A loop's prompt is resent at every call; with a provider cache most of it is read back at about a tenth of the price.
A fleet loop of 73 calls on a 70k-token prompt reported 6.09M tokens, 95 % of them cache reads, and its 6M token
budget ended it as if it had done 6M tokens of work. The budget now charges a cache-read token
`engineer_loop_cache_read_weight` (default 0.1) of an uncached one; `tokens` still reports what the provider
counted; a ceiling on model calls (default twice the tool-call budget) bounds the calls the discount allows.
No network: the model is scripted.

    PYTHONPATH=. python -m pytest tests/test_loop_token_budget.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage

from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug import loop_engineer as L

from test_loop_engineer import Scripted, call, ctx  # noqa: E402


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


def usage(inp, out, cached):
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out,
            "input_token_details": {"cache_read": cached}}


def with_usage(msg, u):
    msg.usage_metadata = u
    return msg


def test_count_usage_discounts_cache_reads():
    st = {"tokens": 0}
    L.count_usage(st, usage(100_000, 1000, 95_000), 0.1)
    assert st["tokens"] == 101_000
    assert st["cache_read_tokens"] == 95_000
    assert st["budget_tokens"] == 5000 + 9500 + 1000
    L.count_usage(st, {"input_tokens": 10, "output_tokens": 5}, 0.1)       # no cache details: as reported
    assert st["budget_tokens"] == 15_500 + 15 and st["tokens"] == 101_015
    L.count_usage(st, None, 0.1)
    assert st["tokens"] == 101_015


def test_count_usage_never_discounts_more_than_the_input():
    st = {"tokens": 0}
    L.count_usage(st, usage(1000, 10, 5000), 0.0)
    assert st["budget_tokens"] == 10


def test_settings_defaults():
    c = PlanContext(main_task="t", engineer_mode="loop", engineer_loop_max_tool_calls=40)
    assert L.cache_read_weight(c) == 0.1 and L.max_model_calls(c) == 80
    c2 = PlanContext(main_task="t", engineer_loop_cache_read_weight=1.0, engineer_loop_max_model_calls=7)
    assert L.cache_read_weight(c2) == 1.0 and L.max_model_calls(c2) == 7
    assert L.cache_read_weight(PlanContext(main_task="t", engineer_loop_cache_read_weight=5)) == 1.0


def _grep_turns(n, inp, cached):
    return [with_usage(call("glob", pattern=f"*{i}*"), usage(inp, 500, cached)) for i in range(n)]


def _run(tmp_path, monkeypatch, replies, **kw):
    model = Scripted(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    return L.run_loop(ctx(**kw), "SYSTEM", tmp_path, 1, 1)


def test_cache_reads_do_not_spend_the_token_budget_as_resends(tmp_path, monkeypatch):
    # 8 calls of 100k prompt tokens, 95k of them cached: 804k reported, 8 * (5k + 9.5k + 0.5k) = 120k charged.
    replies = _grep_turns(8, 100_000, 95_000) + [AIMessage("done"), AIMessage("done"), AIMessage("done")]
    res = _run(tmp_path, monkeypatch, replies, engineer_loop_max_tokens=500_000)
    assert res["stop"] != "token budget"
    assert res["tokens"] >= 800_000 and res["cache_read_tokens"] == 8 * 95_000
    assert res["budget_tokens"] == 8 * 15_000


def test_weight_one_counts_tokens_as_reported(tmp_path, monkeypatch):
    replies = _grep_turns(8, 100_000, 95_000) + [AIMessage("account")]
    res = _run(tmp_path, monkeypatch, replies, engineer_loop_max_tokens=500_000, engineer_loop_cache_read_weight=1.0)
    assert res["stop"] == "token budget"
    assert res["budget_tokens"] == res["tokens"]


def test_the_model_call_ceiling_ends_the_loop(tmp_path, monkeypatch):
    replies = _grep_turns(10, 1000, 0) + [AIMessage("account")]
    res = _run(tmp_path, monkeypatch, replies, engineer_loop_max_model_calls=4)
    assert res["stop"] == "model-call budget"
    assert res["model_calls"] == 5          # four, then the wrap-up account


def test_the_steps_share_is_charged_the_budget_tokens(tmp_path, monkeypatch):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes as sd

    script = "if __name__ == '__main__':\n    print('result 42')\n"
    replies = [with_usage(call("write", path="codebase/step_1.py", content=script), usage(100_000, 100, 90_000)),
               with_usage(call("shell", command="python codebase/step_1.py"), usage(100_000, 100, 90_000)),
               with_usage(AIMessage("done"), usage(100_000, 100, 90_000))]
    model = Scripted(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    (tmp_path / "codebase").mkdir()
    state = {"step": Step(sub_task="s", sub_task_agent="engineer", bullet_points=["b"]), "step_number": 1,
             "work_dir": str(tmp_path), "attempts": 0}
    from types import SimpleNamespace

    out = sd._loop_engineer_attempt(state, SimpleNamespace(context=ctx()), "", 1, None, [])
    assert out["loop_tokens_used"] == 3 * (10_000 + 9_000 + 100)
