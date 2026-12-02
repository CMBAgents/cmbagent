"""The loop's compaction rule (`loop_engineer._compaction_middleware`) and the half-budget reminder.

A benchmark pilot found compaction on 1,134 of 1,335 loop calls while prompts averaged 33-36k tokens. The cause,
reproduced here: LangChain's `SummarizationMiddleware` also fires when the provider-reported `total_tokens` of the
last call reaches the trigger. That number counts the system prompt and the call's own output, while the trigger
is computed for the conversation alone (system prompt subtracted). A conversation compacted to a third of the trigger
still reported more than the trigger on the next call, so compaction ran again on nearly every turn.

Now compaction:
- runs on the estimated conversation size only;
- ends at about half the trigger;
- never runs on two calls in a row below the window's hard limit;
- counts its time and tokens in the budgets, and is recorded when it happens;
- a failed summary leaves the conversation as it is.
A loop past half its budget without the step's script is reminded once to write and run it. No network.

    PYTHONPATH=. python -m pytest tests/test_loop_compaction.py
"""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug import loop_engineer as L

from test_loop_engineer import Scripted  # noqa: E402


@pytest.fixture(autouse=True)
def _local_execution(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


class Provider(Scripted):
    """A scripted model that says it is an OpenAI-compatible one, as the loop's real models do, so the base
    middleware's reported-usage check is live; its summaries report token usage."""
    summary_usage: int = 0
    fail_summary: bool = False

    def _get_ls_params(self, stop=None, **kw):
        return {"ls_provider": "openai", "ls_model_name": "m", "ls_model_type": "chat"}

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        text = " ".join(" ".join(str(m.content) for m in messages).split())
        if "will be replaced by your summary" in text:
            self.summaries += 1
            if self.fail_summary:
                raise RuntimeError("summary server down")
            msg = AIMessage("## Objective\n- the summary")
            msg.usage_metadata = {"input_tokens": self.summary_usage, "output_tokens": 100,
                                  "total_tokens": self.summary_usage + 100}
            return ChatResult(generations=[ChatGeneration(message=msg)])
        return super()._generate(messages, stop, run_manager, **kwargs)


def turn(i, chars, reported=36000):
    """A tool call printing `chars` characters, reporting `reported` total tokens like a real call whose prompt
    holds the system prompt and whose output holds its reasoning."""
    m = AIMessage("", tool_calls=[{"name": "shell", "args": {"command": f"python -c \"print({i}, 'x' * {chars})\""},
                                   "id": f"t{i}", "type": "tool_call"}])
    m.usage_metadata = {"input_tokens": reported - 6000, "output_tokens": 6000, "total_tokens": reported}
    m.response_metadata = {"model_provider": "openai", "finish_reason": "tool_calls"}
    return m


def run(tmp_path, monkeypatch, replies, model_cls=Provider, window=65536, system="SYSTEM " * 6000, **kw):
    model = model_cls(replies=replies, seen=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    monkeypatch.setattr(L, "context_window", lambda c, model=None: window)
    base = dict(main_task="t", engineer_mode="loop", engineer_loop_max_tool_calls=60, engineer_loop_max_wall_s=600)
    base.update(kw)
    res = L.run_loop(PlanContext(**base), system, tmp_path, 1, 1)
    events = [json.loads(x) for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    return res, model, events


def test_reported_usage_above_the_trigger_no_longer_refires_compaction(tmp_path, monkeypatch):
    """20 turns of ~2k tokens each under a ~29k trigger; every call reports 36k (14k system prompt, 6k output).
    The base middleware's reported-usage rule compacted on 15 of 22 calls; the conversation itself reaches the
    trigger once."""
    replies = [turn(i, 6000) for i in range(20)] + [AIMessage("done")] * 2
    res, model, events = run(tmp_path, monkeypatch, replies)
    start = events[0]
    assert start["compaction_trigger"] < 36000
    assert res["compactions"] <= 1 and model.summaries == res["compactions"]


def test_a_compaction_ends_at_about_half_the_trigger_and_is_recorded_when_it_happens(tmp_path, monkeypatch):
    replies = [turn(i, 12000) for i in range(16)] + [AIMessage("done")] * 2
    res, model, events = run(tmp_path, monkeypatch, replies)
    comps = [e for e in events if e["kind"] == "compaction"]
    assert comps and len(comps) == res["compactions"] <= 4
    for c in comps:
        assert c["tokens_before"] >= c["trigger"] and c["tokens_after"] <= 0.5 * c["trigger"], c
    # recorded at the call it precedes, not one call later
    model_calls = [i for i, e in enumerate(events) if e["kind"] == "model"]
    first = events.index(comps[0])
    assert sum(1 for i in model_calls if i < first) == comps[0]["at_model_call"] - 1


def test_compaction_never_runs_on_consecutive_calls(tmp_path, monkeypatch):
    """Every turn adds more than the trigger: compaction would be due on every call, and runs on every other."""
    replies = [turn(i, 30000, reported=20000) for i in range(10)] + [AIMessage("done")] * 2
    res, model, events = run(tmp_path, monkeypatch, replies, system="S", engineer_loop_compact_at_tokens=8000)
    at = [e["at_model_call"] for e in events if e["kind"] == "compaction"]
    assert len(at) >= 3 and res["compactions_deferred"] >= 2
    assert all(b - a >= 2 for a, b in zip(at, at[1:])), at


def test_past_the_hard_limit_a_second_compaction_is_allowed(tmp_path, monkeypatch):
    """The window rule wins over the spacing rule: a conversation that would not fit the next call is compacted."""
    sizes = L.compaction_sizes(16000, 4000, 1, 90000)
    assert sizes["trigger"] < sizes["hard"]
    replies = [turn(i, 40000, reported=1000) for i in range(6)] + [AIMessage("done")] * 2
    res, _, events = run(tmp_path, monkeypatch, replies, window=16000, system="S",
                         engineer_loop_max_output_tokens=4000)
    at = [e["at_model_call"] for e in events if e["kind"] == "compaction"]
    assert any(b - a == 1 for a, b in zip(at, at[1:])) and \
        all(e["tokens_before"] >= sizes["hard"] for e in events if e["kind"] == "compaction" and
            e["at_model_call"] - 1 in at)


def test_compaction_time_and_tokens_count_in_the_budget_and_the_record(tmp_path, monkeypatch):
    class Costly(Provider):
        summary_usage: int = 5000

    replies = [turn(i, 12000, reported=1000) for i in range(8)] + [AIMessage("done")] * 2
    res, model, events = run(tmp_path, monkeypatch, replies, model_cls=Costly)
    assert res["compactions"] >= 1 and res["compaction_tokens"] == 5100 * res["compactions"]
    assert res["tokens"] >= res["compaction_tokens"] and res["compaction_s"] >= 0
    from cmbagent_lg.workflow import run_timing as T

    T.loop_done(PlanContext(main_task="t", engineer_mode="loop"), str(tmp_path), 1, 1, res)
    loop = json.loads((tmp_path / "logs" / "timing.json").read_text())["steps"]["1"]["loops"][0]
    assert loop["compactions"] == res["compactions"] and loop["compaction_tokens"] == res["compaction_tokens"]


def test_the_summary_tokens_can_end_the_loop_on_its_token_budget(tmp_path, monkeypatch):
    class Costly(Provider):
        summary_usage: int = 50000

    replies = [turn(i, 12000, reported=1000) for i in range(12)] + [AIMessage("account")] * 3
    res, _, _ = run(tmp_path, monkeypatch, replies, model_cls=Costly, engineer_loop_max_tokens=60000)
    assert res["stop"] == "token budget" and res["compactions"] >= 1


def test_a_failed_summary_leaves_the_conversation(tmp_path, monkeypatch):
    class Broken(Provider):
        fail_summary: bool = True

    replies = [turn(i, 12000, reported=1000) for i in range(8)] + [AIMessage("done")] * 2
    res, model, events = run(tmp_path, monkeypatch, replies, model_cls=Broken)
    errs = [e for e in events if e["kind"] == "compaction"]
    assert errs and all("summary server down" in e["error"] for e in errs) and res["compactions"] == 0
    assert not any("summary of the conversation" in str(m.content) for m in model.seen[-1])


def test_compaction_sizes():
    s = L.compaction_sizes(65536, 16000, 14000, 90000)
    assert s["hard"] == 65536 - 16000 - 14000 - 1000 and s["trigger"] == int(0.85 * s["hard"])
    assert s["keep"] + s["summary_cap"] <= 0.5 * s["trigger"]
    big = L.compaction_sizes(200000, 16000, 10000, 90000)
    assert big["trigger"] == 80000 and big["keep"] == 12000


# ── half-budget reminder ─────────────────────────────────────────────────


def test_a_loop_without_a_script_at_half_its_budget_is_reminded_once(tmp_path, monkeypatch):
    replies = [turn(i, 10, reported=100) for i in range(8)] + [AIMessage("done")] * 3
    res, model, events = run(tmp_path, monkeypatch, replies, engineer_loop_max_tool_calls=10, system="S")
    reminders = [e for e in events if e["kind"] == "reminder"]
    assert len(reminders) == 1
    seen = [" ".join(str(m.content).split()) for m in model.seen[-1]]
    assert sum("Half of this step's budget is used" in t for t in seen) == 1


def test_no_reminder_when_the_script_exists(tmp_path, monkeypatch):
    from test_loop_engineer import call

    replies = [call("write", path="codebase/step_1.py", content="print('r')\n")] + \
        [turn(i, 10, reported=100) for i in range(7)] + [call("shell", command="python codebase/step_1.py"),
                                                          AIMessage("done")]
    res, _, events = run(tmp_path, monkeypatch, replies, engineer_loop_max_tool_calls=10, system="S")
    assert not [e for e in events if e["kind"] == "reminder"] and res["final_run_ok"]
