"""The loop's compaction rule (`loop_engineer._compaction_middleware`) and the half-budget reminder.

A benchmark pilot found compaction on 1,134 of 1,335 loop calls while prompts averaged 33-36k tokens. The cause,
reproduced here: LangChain's `SummarizationMiddleware` also fires when the provider-reported `total_tokens` of the
last call reaches the trigger. That number counts the system prompt and the call's own output, while the trigger
is computed for the conversation alone (system prompt subtracted). A conversation compacted to a third of the trigger
still reported more than the trigger on the next call, so compaction ran again on nearly every turn.

Now compaction:
- runs on the estimated conversation size, or on the reported prompt of a call made since the last compaction
  compared like with like, so an estimate that under-counts cannot overflow the window;
- ends at about half the trigger, with one tool result kept inline up to half of what compaction keeps;
- never runs on two calls in a row below the window's hard limit;
- counts its time and tokens in the budgets, and is recorded when it happens;
- after a failed summary keeps the conversation, or, past the window's limit, drops the oldest turns, and does not
  retry the summary on every call.
A loop past half its budget without the step's script is reminded once to write and run it. No network.

    PYTHONPATH=. python -m pytest tests/test_loop_compaction.py
"""

import json
import os
import sys
import time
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
    """A scripted model that says it is an OpenAI-compatible one, as the loop's real models do (so the base
    middleware's reported-usage rule would be live), and reports usage as a server would: the system prompt's
    tokens as the estimate, the conversation's at `factor` times it, plus 6000 output tokens. With `window`, a
    prompt that does not leave `max_out` tokens free is refused, as a server answers a too-long request. Summaries
    report `summary_usage` tokens, or fail."""
    summary_usage: int = 0
    fail_summary: bool = False
    factor: float = 1.0
    window: int = 0
    max_out: int = 16000
    prompts: list = []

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
        system = [m for m in messages if m.type == "system"]
        rest = [m for m in messages if m.type != "system"]
        real = L.estimate_tokens(system) + int(self.factor * L.estimate_tokens(rest))
        self.prompts.append(real)
        if self.window and real + self.max_out > self.window:
            raise ValueError(f"the prompt ({real} tokens) does not fit the context window ({self.window})")
        res = super()._generate(messages, stop, run_manager, **kwargs)
        msg = res.generations[0].message
        msg.usage_metadata = {"input_tokens": real, "output_tokens": 6000, "total_tokens": real + 6000}
        msg.response_metadata = {"model_provider": "openai", "finish_reason": "tool_calls" if msg.tool_calls
                                 else "stop"}
        return res


def turn(i, chars, parallel=1):
    """One reply with `parallel` tool calls, each printing `chars` characters."""
    calls = [{"name": "shell", "args": {"command": f"python -c \"print({i}{j}, 'x' * {chars})\""},
              "id": f"t{i}_{j}", "type": "tool_call"} for j in range(parallel)]
    return AIMessage("", tool_calls=calls)


def run(tmp_path, monkeypatch, replies, model_cls=Provider, window=65536, system="SYSTEM " * 6000, model_kw=None,
        **kw):
    model = model_cls(replies=replies, seen=[], prompts=[], **(model_kw or {}))
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    monkeypatch.setattr(L, "context_window", lambda c, model=None: window)
    base = dict(main_task="t", engineer_mode="loop", engineer_loop_max_tool_calls=200, engineer_loop_max_wall_s=600)
    base.update(kw)
    res = L.run_loop(PlanContext(**base), system, tmp_path, 1, 1)
    events = [json.loads(x) for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    return res, model, events


def comps(events, action=None):
    return [e for e in events if e["kind"] == "compaction" and (action is None or e.get("action") == action)]


def test_reported_usage_no_longer_refires_compaction(tmp_path, monkeypatch):
    """20 turns of ~2k tokens under a ~29k trigger with a 14k system prompt; every call reports its prompt (system
    prompt included) and 6000 output tokens. Comparing that total with the conversation-only trigger compacted on 15
    of 22 calls; the conversation itself reaches the trigger about once."""
    replies = [turn(i, 6000) for i in range(20)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies)
    assert events[0]["compaction_trigger"] < 36000
    assert res["compactions"] <= 1 and model.summaries == res["compactions"] and res["stop"] == "done"


def test_an_estimate_that_undercounts_does_not_overflow_the_window(tmp_path, monkeypatch):
    """Printed numbers: the server counts 2.5 times the estimate. Under the estimate alone the conversation stays
    below the trigger while the prompt overflows the window and the call is refused; the reported prompt size
    (like with like: input tokens against the window less the output limit) compacts in time, without re-firing."""
    replies = [turn(i, 6000) for i in range(24)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies, model_kw={"factor": 2.5, "window": 65536})
    assert res["stop"] == "done" and res["error"] is None
    assert max(model.prompts) + 16000 <= 65536
    at = [e["at_model_call"] for e in comps(events, "summarised")]
    assert 1 <= len(at) <= 8 and all(b - a >= 2 for a, b in zip(at, at[1:])), at
    assert res["token_ratio"] >= 2.0


def test_full_page_outputs_do_not_compact_every_call(tmp_path, monkeypatch):
    """Every turn returns a full 60 KB output: one tool result is cut inline to half of what compaction keeps (the
    whole of it in a saved file), so a compaction ends near half the trigger and they stay spaced."""
    replies = [turn(i, 60000) for i in range(20)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies)
    c = comps(events, "summarised")
    calls = res["model_calls"]
    assert c and len(c) <= calls // 3, (len(c), calls)
    for e in c:
        assert e["tokens_after"] <= 0.6 * e["trigger"], e
    tool_texts = [str(m.content) for m in model.seen[-1] if m.type == "tool"]
    keep = events[0]["keep"]
    assert all(L.estimate_tokens([t]) <= keep // 2 + 200 for t in tool_texts)
    assert any("full output saved to" in t for t in tool_texts)


def test_compaction_never_runs_on_consecutive_calls(tmp_path, monkeypatch):
    """Six parallel results a turn add more than the trigger leaves after a compaction: compaction would be due on
    every call and runs on every other."""
    replies = [turn(i, 4000, parallel=6) for i in range(12)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies, system="S", engineer_loop_compact_at_tokens=8000)
    at = [e["at_model_call"] for e in comps(events, "summarised")]
    assert len(at) >= 3 and res["compactions_deferred"] >= 2
    assert all(b - a >= 2 for a, b in zip(at, at[1:])), at


def test_a_failed_summary_past_the_hard_limit_drops_the_oldest_turns(tmp_path, monkeypatch):
    """The summary call fails every time while the prompt grows past what the window takes: the loop drops the
    oldest turns (calls kept with their results) so the next call fits, retries the summary only every few calls,
    and accounts for the failures."""
    class Broken(Provider):
        fail_summary: bool = True

    replies = [turn(i, 12000, parallel=2) for i in range(16)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies, model_cls=Broken, window=40000, system="S",
                             model_kw={"window": 40000})
    assert res["stop"] == "done" and res["error"] is None
    assert res["history_dropped"] >= 1 and comps(events, "oldest turns dropped")
    assert model.summaries == res["compactions_failed"] <= res["model_calls"] // 2
    assert res["compaction_s"] >= 0 and res["compactions"] == 0
    last = model.seen[-1]
    assert any("could not be summarised" in " ".join(str(m.content).split()) for m in last)
    ids = {c["id"] for m in last if m.type == "ai" for c in m.tool_calls}
    assert all(m.tool_call_id in ids for m in last if m.type == "tool")


def test_a_failed_summary_below_the_hard_limit_keeps_the_conversation(tmp_path, monkeypatch):
    class Broken(Provider):
        fail_summary: bool = True

    replies = [turn(i, 12000) for i in range(8)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies, model_cls=Broken)
    errs = comps(events)
    assert errs and all(e["action"] == "conversation kept" for e in errs) and res["compactions"] == 0
    assert not any("summary of the conversation" in str(m.content) for m in model.seen[-1])


def test_compaction_time_and_tokens_count_in_the_budget_and_the_record(tmp_path, monkeypatch):
    class Costly(Provider):
        summary_usage: int = 5000

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if "will be replaced by your summary" in " ".join(" ".join(str(m.content) for m in messages).split()):
                time.sleep(0.2)
            return super()._generate(messages, stop, run_manager, **kwargs)

    replies = [turn(i, 12000) for i in range(10)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies, model_cls=Costly)
    assert res["compactions"] >= 1 and res["compaction_tokens"] == 5100 * res["compactions"]
    assert res["compaction_s"] >= 0.2 * res["compactions"] and res["model_s"] >= res["compaction_s"]
    assert len(model.prompts) == res["model_calls"]
    assert res["tokens"] == res["compaction_tokens"] + sum(p + 6000 for p in model.prompts)
    from cmbagent_lg.workflow import run_timing as T

    T.loop_done(PlanContext(main_task="t", engineer_mode="loop"), str(tmp_path), 1, 1, res)
    loop = json.loads((tmp_path / "logs" / "timing.json").read_text())["steps"]["1"]["loops"][0]
    assert loop["compactions"] == res["compactions"] and loop["compaction_tokens"] == res["compaction_tokens"]
    assert loop["compaction_s"] == res["compaction_s"] > 0


def test_the_summary_tokens_can_end_the_loop_on_its_token_budget(tmp_path, monkeypatch):
    class Costly(Provider):
        summary_usage: int = 500000

    replies = [turn(i, 12000) for i in range(12)] + [AIMessage("account"), AIMessage("account"), AIMessage("account")]
    res, _, _ = run(tmp_path, monkeypatch, replies, model_cls=Costly, engineer_loop_max_tokens=600000)
    assert res["stop"] == "token budget" and res["compactions"] >= 1


def test_the_summary_is_told_its_size_limit():
    from cmbagent_lg.self_debug.prompts import LOOP_ENGINEER_YAML as Y

    assert "{max_words}" in Y["summary_prompt"] and "{messages}" in Y["summary_prompt"]


def test_compaction_sizes():
    s = L.compaction_sizes(65536, 16000, 14000, 90000)
    assert s["hard"] == 65536 - 16000 - 14000 - 1000 and s["trigger"] == int(0.85 * s["hard"])
    assert s["keep"] + s["summary_cap"] <= 0.5 * s["trigger"]
    big = L.compaction_sizes(200000, 16000, 10000, 90000)
    assert big["trigger"] == 80000 and big["keep"] == 12000


def test_a_long_system_prompt_leaves_the_conversation_at_least_half_of_compact_at():
    # A late step of a fleet run: a 70k-token system prompt left 19k of conversation, less than the step's script;
    # the loop paged the script in, compacted, and paged it in again until its token budget was spent.
    s = L.compaction_sizes(1048576, 16000, 70678, 90000)
    assert s["trigger"] == 45000 and s["keep"] == 12000
    assert L.compaction_sizes(1048576, 16000, 30000, 90000)["trigger"] == 60000       # above the floor: unchanged
    # the window still bounds it: a small window keeps 85 % of what fits
    small = L.compaction_sizes(131072, 16000, 70000, 90000)
    assert small["trigger"] == int(0.85 * small["hard"]) < 45000


def test_the_hard_limit_uses_the_models_own_output_limit(tmp_path, monkeypatch):
    class WithLimit(Provider):
        max_tokens: int = 30000

    _, _, events = run(tmp_path, monkeypatch, [AIMessage("done"), AIMessage("done")], model_cls=WithLimit,
                       system="S", engineer_loop_max_output_tokens=None)
    assert events[0]["compaction_hard"] == L.compaction_sizes(65536, 30000, events[0]["system_tokens"], 90000)["hard"]


# ── half-budget reminder ─────────────────────────────────────────────────


def test_a_loop_without_a_script_at_half_its_budget_is_reminded_once(tmp_path, monkeypatch):
    replies = [turn(i, 10) for i in range(8)] + [AIMessage("done"), AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies, engineer_loop_max_tool_calls=10, system="S")
    reminders = [e for e in events if e["kind"] == "reminder"]
    assert len(reminders) == 1
    seen = [" ".join(str(m.content).split()) for m in model.seen[-1]]
    assert sum("Half of this step's budget is used" in t for t in seen) == 1


def test_no_reminder_when_the_script_exists(tmp_path, monkeypatch):
    from test_loop_engineer import call

    replies = [call("write", path="codebase/step_1.py", content="print('r')\n")] + \
        [turn(i, 10) for i in range(7)] + [call("shell", command="python codebase/step_1.py"),
                                                          AIMessage("done")]
    res, _, events = run(tmp_path, monkeypatch, replies, engineer_loop_max_tool_calls=10, system="S")
    assert not [e for e in events if e["kind"] == "reminder"] and res["final_run_ok"]


def test_a_result_cut_at_compaction_says_where_its_full_output_is(tmp_path, monkeypatch):
    replies = [turn(i, 30000, parallel=6) for i in range(8)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies)
    assert res["compactions"] >= 1
    cut = [str(m.content) for msgs in model.seen for m in msgs
           if m.type == "tool" and "[cut at compaction" in str(m.content)]
    assert cut
    for text in cut:
        where = text.rsplit("full output in ", 1)[1].rstrip("]")
        assert Path(where).is_file() and "x" * 1000 in Path(where).read_text()


def test_a_transient_summary_failure_is_retried_before_the_history_is_dropped(tmp_path, monkeypatch):
    class Flaky(Provider):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            text = " ".join(" ".join(str(m.content) for m in messages).split())
            if "will be replaced by your summary" in text and self.summaries == 0:
                self.summaries += 1
                raise RuntimeError("summary call timed out once")
            return super()._generate(messages, stop, run_manager, **kwargs)

    replies = [turn(i, 12000, parallel=2) for i in range(14)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = run(tmp_path, monkeypatch, replies, model_cls=Flaky, window=40000, system="S",
                             model_kw={"window": 40000})
    assert res["stop"] == "done" and res["compactions_failed"] == 1 and res["compactions"] >= 1
    assert res["history_dropped"] == 0 and not comps(events, "oldest turns dropped")
