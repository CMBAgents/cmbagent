"""The settings of the loop's compaction summary, and what a summary call leaves in the records.

A loop shortens a long conversation by asking a model for a summary (`loop_engineer._compaction_middleware`). The
call used to be the loop's own in every respect: its registry entry, its request fields, its output limit, and a
size asked for that grows with the compaction trigger. Three `PlanContext` settings, each None by default, now
choose them, and a loop with none of them asks and records exactly as before (the `BASE` values below were
computed with this file's `base_scenario` on the commit before the settings existed):

- `engineer_loop_summary_model`: the summary call, and only it, goes to a client built for that registry entry
  with the `summariser` role (the entry's own `max_tokens` and request fields); an unknown name is refused at the
  start;
- `engineer_loop_summary_max_output_tokens`: the output limit of the summary request, whichever client makes it;
  the summary is never asked for more than that limit;
- `engineer_loop_summary_cap_tokens`: an upper bound on the size the summary is asked for and cut at, which leaves
  the trigger and the part kept verbatim as they are.

The records: the compaction record says which model made the summary, why its reply ended, whether it was cut at the
output limit or at its size, whether the empty-answer retry fired, and the tokens and seconds of every request; the
first reply of an empty-answer retry, which nothing counted, is in the token budget. A summary model whose request
fails is replaced for that summary by the loop's client, so it costs a loop no history. Every call of a registry
client names its entry in the run metadata, for a cost record per entry. The model server is a stub (`Server`, in
the place of `ChatOpenAI._generate`); no network.

    PYTHONPATH=. python -m pytest tests/test_loop_summary_settings.py
"""

import hashlib
import json
import os
import re
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

import cmbagent_lg.llms as llms
from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug import loop_engineer as L

from test_loop_compaction import Provider, comps, turn  # noqa: E402

SUMMARY_MARK = "will be replaced by your summary"
CUT_NOTE = "[summary cut at its size limit]"
SYSTEM = "SYSTEM " * 6000


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    monkeypatch.delenv("LLM_ENDPOINTS", raising=False)
    llms.chat_model.cache_clear()
    yield
    llms.chat_model.cache_clear()


def _flat(messages) -> str:
    return " ".join(" ".join(str(m.content) for m in messages).split())


def _events(tmp_path):
    return [json.loads(x) for x in (tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]


def _asked_words(text: str) -> int:
    return int(re.search(r"Keep the whole summary under (\d+) words", text).group(1))


# ── a loop with none of the settings: the values of the commit before them ──────────────────────────────────────


class Recorder(Provider):
    """`Provider` that also keeps the summary requests it gets, and answers them as `summary_reply` says."""
    asked: list = []
    summary_reply: object = None

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if SUMMARY_MARK in _flat(messages):
            self.asked.append(messages)
            if self.summary_reply is not None:
                self.summaries += 1
                return ChatResult(generations=[ChatGeneration(message=self.summary_reply())])
        return super()._generate(messages, stop, run_manager, **kwargs)


def fake_loop(tmp_path, monkeypatch, replies, model_kw=None, window=65536, system=SYSTEM, **kw):
    model = Recorder(replies=replies, seen=[], prompts=[], asked=[], **(model_kw or {}))
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    monkeypatch.setattr(L, "context_window", lambda c, model=None: window)
    base = dict(main_task="t", engineer_mode="loop", engineer_loop_max_tool_calls=200, engineer_loop_max_wall_s=600)
    base.update(kw)
    res = L.run_loop(PlanContext(**base), system, tmp_path, 1, 1)
    return res, model, _events(tmp_path)


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


SIZE_ARGS = ((65536, 16000, 14000, 90000), (200000, 16000, 10000, 90000), (1048576, 16000, 70678, 90000),
             (1048576, 48000, 30000, 300000), (131072, 16000, 70000, 90000))
COMPACTION_KEYS = ("action", "at_model_call", "error", "hard", "kind", "messages_after", "messages_before", "ratio",
                   "script", "summary", "tokens_after", "tokens_before", "trigger")
START_KEYS = ("attempt", "compact_at_tokens", "compaction_hard", "compaction_trigger", "habits", "keep", "kind",
              "max_output", "model", "reasoning_budget", "reasoning_control", "step", "summary_cap", "system_tokens",
              "window")
RESULT_KEYS = ("tokens", "budget_tokens", "compaction_tokens", "summary_calls", "compactions", "model_calls",
               "token_split", "stop")


def base_scenario(tmp_path, monkeypatch) -> dict:
    """Ten turns of 12 KB under a 29k trigger, one compaction: every request the model got (the loop's turns and
    the summary request, the run directory's path taken out), the compaction and start records without their
    times, the counts of the result, and `compaction_sizes` for five loops. It uses nothing the commit before the
    settings did not have, so the same function gave `BASE` there."""
    def text(v):
        return str(v).replace(str(tmp_path), "<RUN>").replace(os.path.realpath(str(tmp_path)), "<RUN>")

    replies = [turn(i, 12000) for i in range(10)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = fake_loop(tmp_path, monkeypatch, replies, model_kw={"summary_usage": 5000})

    def plain(requests):
        return [[(m.type, text(m.content), [c["args"] for c in getattr(m, "tool_calls", [])]) for m in msgs]
                for msgs in requests]

    return {
        "turn_requests": len(model.seen), "turn_requests_sha": _sha(plain(model.seen)),
        "summary_requests": len(model.asked), "summary_requests_sha": _sha(plain(model.asked)),
        "summary_asked_words": [_asked_words(_flat(m)) for m in model.asked],
        "compactions": [{k: (text(e[k]) if isinstance(e[k], str) else e[k]) for k in COMPACTION_KEYS}
                        for e in comps(events)],
        "start": {k: events[0][k] for k in START_KEYS},
        "result": {k: res[k] for k in RESULT_KEYS},
        "sizes": [L.compaction_sizes(*a) for a in SIZE_ARGS],
    }


# `base_scenario` on the commit before the settings (the parent of the commit that added this file).
BASE = {
    "turn_requests": 12,
    "turn_requests_sha": "72f5e5a627092ccbdac45dab1f87cb318200ecbeb95ab1b581e9a2cf5b580ab8",
    "summary_requests": 1,
    "summary_requests_sha": "303e6330728cd1cd31926449fb5a0dcc0da8e9cde51689f63e26b3ed2020d7ef",
    "summary_asked_words": [2641],
    "compactions": [{"action": "summarised", "at_model_call": 9, "error": None, "hard": 34531, "kind": "compaction",
                     "messages_after": 5, "messages_before": 17, "ratio": 1.0, "script": "no script yet",
                     "summary": "## Objective\n- the summary", "tokens_after": 8137, "tokens_before": 32438,
                     "trigger": 29351}],
    "start": {"attempt": 1, "compact_at_tokens": 90000, "compaction_hard": 34531, "compaction_trigger": 29351,
              "habits": True, "keep": 8805, "kind": "start", "max_output": 16000, "model": llms._DEFAULT_MODEL,
              "reasoning_budget": None, "reasoning_control": "none", "step": 1, "summary_cap": 4402,
              "system_tokens": 14005, "window": 65536},
    "result": {"tokens": 411626, "budget_tokens": 411626, "compaction_tokens": 5100, "summary_calls": 1,
               "compactions": 1, "model_calls": 12, "stop": "done",
               "token_split": {"input": 339526, "fresh_input": 339526, "cache_read": 0, "output": 72100,
                               "reasoning": 0}},
    "sizes": [{"hard": 34536, "trigger": 29355, "keep": 8806, "summary_cap": 4403},
              {"hard": 173000, "trigger": 80000, "keep": 12000, "summary_cap": 12000},
              {"hard": 960898, "trigger": 45000, "keep": 12000, "summary_cap": 6750},
              {"hard": 969576, "trigger": 270000, "keep": 12000, "summary_cap": 40500},
              {"hard": 44072, "trigger": 37461, "keep": 11238, "summary_cap": 5619}],
}


def test_a_loop_with_none_of_the_settings_asks_and_records_as_before(tmp_path, monkeypatch):
    """The requests (the loop's and the summary's), the compaction and start records and the counts are those of
    the commit before the settings; the new fields are added to the records and change none of them."""
    assert base_scenario(tmp_path, monkeypatch) == BASE
    events = _events(tmp_path)
    start, rec, end = events[0], comps(events)[0], events[-1]
    # what the settings would change is recorded as left alone
    assert start["summary_model"] == start["model"] and start["summary_cap_tokens"] is None
    assert start["summary_max_output"] is None and start["summary_notes"] == []
    assert rec["summary_model"] == start["model"] and rec["summary_retry"] is False
    assert rec["summary_cut_at_output_limit"] is False and rec["summary_cut_at_cap"] is False
    assert [r["tokens"]["input"] + r["tokens"]["output"] for r in rec["summary_requests"]] == [5100]
    assert end["summary_model"] == start["model"] and end["summary_retries"] == 0 == end["summary_output_cuts"]
    assert end["tokens_by_model"] == {start["model"]: BASE["result"]["token_split"]}


def test_without_a_summary_setting_the_summary_client_is_the_loops_own():
    loop_client = Provider(replies=[])
    client, record = L.summary_client(PlanContext(main_task="t", engineer_mode="loop"), loop_client)
    assert client is loop_client and record["own"] is False and record["chosen"] is False and record["notes"] == []


def test_compaction_sizes_without_a_bound_are_those_of_before():
    assert [L.compaction_sizes(*a, summary_cap_tokens=None) for a in SIZE_ARGS] == BASE["sizes"]
    assert [L.compaction_sizes(*a) for a in SIZE_ARGS] == BASE["sizes"]


# ── the bound on the summary's size ──────────────────────────────────────────────────────────────────────────────


def test_the_cap_bounds_the_summary_size_and_leaves_trigger_keep_and_hard():
    for args, before in zip(SIZE_ARGS, BASE["sizes"]):
        bounded = L.compaction_sizes(*args, summary_cap_tokens=5000)
        assert bounded["summary_cap"] == min(before["summary_cap"], 5000)
        assert {k: bounded[k] for k in ("hard", "trigger", "keep")} == {k: before[k] for k in ("hard", "trigger", "keep")}
    # a bound above 15 % of the trigger changes nothing; the trigger can be raised without the summary growing
    assert L.compaction_sizes(*SIZE_ARGS[0], summary_cap_tokens=10 ** 6) == BASE["sizes"][0]
    low, high = (L.compaction_sizes(1048576, 48000, 30000, at, summary_cap_tokens=6000) for at in (90000, 300000))
    assert low["trigger"] == 60000 and high["trigger"] == 270000 and low["summary_cap"] == high["summary_cap"] == 6000


def test_the_cap_reaches_the_word_count_the_cut_and_the_start_record(tmp_path, monkeypatch):
    """A loop whose summary would be asked for 4402 tokens, bounded at 1500: the prompt asks for 900 words (0.6 a
    token), a reply longer than that is cut at 4500 characters (3 a token) with the note, and the trigger and the
    kept part are those of the loop without the bound."""
    long_reply = "## Objective\n" + "- a fact that was established\n" * 600
    replies = [turn(i, 12000) for i in range(10)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = fake_loop(tmp_path, monkeypatch, replies, engineer_loop_summary_cap_tokens=1500,
                                   model_kw={"summary_reply": lambda: AIMessage(long_reply)})
    start, rec = events[0], comps(events, "summarised")[0]
    assert start["summary_cap"] == 1500 == res["summary_cap"] and start["summary_cap_tokens"] == 1500
    assert (start["compaction_trigger"], start["keep"], start["compaction_hard"]) == (29351, 8805, 34531)
    assert [_asked_words(_flat(m)) for m in model.asked] == [900]
    assert rec["summary"] == long_reply.strip()[:4500] + "\n" + CUT_NOTE
    assert rec["summary_cut_at_cap"] is True and rec["summary_cut_at_output_limit"] is False
    assert rec["trigger"] == 29351 and rec["tokens_before"] == BASE["compactions"][0]["tokens_before"]


@pytest.mark.parametrize("field", ["engineer_loop_summary_cap_tokens", "engineer_loop_summary_max_output_tokens"])
@pytest.mark.parametrize("value", [0, -5, True, 2.5, "4000", 1, 399])
def test_a_size_that_is_not_an_integer_of_at_least_the_minimum_is_refused_when_the_context_is_built(field, value):
    """A summary is never asked for less than 400 tokens, so a lower value would be in the records and in no
    request: it is refused, with the minimum in the message."""
    with pytest.raises(ValueError, match=field + ".*>= 400"):
        PlanContext(main_task="t", **{field: value})
    assert getattr(PlanContext(main_task="t", **{field: 4000}), field) == 4000
    assert getattr(PlanContext(main_task="t", **{field: 400}), field) == 400


# ── a registry, and a stub in the place of its server ────────────────────────────────────────────────────────────


def write_registry(path, entries) -> None:
    """Write the registry file, under another modification time than before, so that it is read again."""
    path.write_text(json.dumps(entries))
    stamp = getattr(write_registry, "stamp", 1_000_000) + 10
    write_registry.stamp = stamp
    os.utime(path, (stamp, stamp))
    llms.chat_model.cache_clear()


@pytest.fixture
def registry(tmp_path_factory, monkeypatch):
    """Three entries for one served model: the loop's, one for the summary with a lower output limit and its own
    request fields, and one whose fields name no summariser. `registry.add(name, entry)` adds one."""
    common = {"base_url": "http://server.invalid/v1", "model": "served-model", "context_tokens": 65536,
              "no_thinking": {"reasoning": "off"}}
    entries = {
        "loop-entry": {**common, "max_tokens": 48000, "extra_body": {"route": "loop"},
                       "thinking": {"coder": {"reasoning": "long"}}},
        "summary-entry": {**common, "max_tokens": 9000, "extra_body": {"route": "summary"},
                          "thinking": {"coder": {"reasoning": "long"}, "summariser": {"reasoning": "short"}}},
        "coder-fields-entry": {**common, "max_tokens": 9000, "extra_body": {"route": "plain"},
                               "thinking": {"coder": {"reasoning": "long"}, "critic": {"reasoning": "other"}}},
    }
    path = tmp_path_factory.mktemp("registry") / "endpoints.json"
    write_registry(path, entries)
    monkeypatch.setenv("LLM_ENDPOINTS", str(path))

    def add(name, entry):
        entries[name] = entry
        write_registry(path, entries)

    return SimpleNamespace(entries=entries, add=add)


class Server:
    """In the place of the server of every registry client (`ChatOpenAI._generate`): it keeps what each request
    carries (the served model id, `max_tokens`, the request fields, whether tools are bound, its text) and answers
    a summary request from `summaries` (the last one again when they run out) and any other from `replies`.

    A reply is an AIMessage, an exception to raise, or for a summary a dict: `text`, `finish`, and `usage` as
    (input, output, cache read). The loop's turns report the prompt as the loop estimates it, `turn_cached` of it
    read from the cache, and 600 output tokens. `refuse(request)` may return an exception, which that summary
    request then raises (a route that is not there). Each request also keeps `entry`, the registry entry its client
    names in the run metadata."""

    def __init__(self, monkeypatch, replies, summaries=None, turn_cached=0, refuse=None):
        from langchain_openai import ChatOpenAI

        self.replies, self.requests, self.turn_cached = list(replies), [], turn_cached
        self.summaries = list(summaries or [{"text": "## Objective\n- the summary", "usage": (5000, 100, 0)}])
        server = self

        def _generate(client, messages, stop=None, run_manager=None, **kwargs):
            payload = client._get_request_payload(messages, stop=stop, **kwargs)
            text = _flat(messages)
            request = {"summary": SUMMARY_MARK in text, "model": payload["model"],
                       "max_tokens": payload.get("max_completion_tokens", payload.get("max_tokens")),
                       "fields": dict(payload.get("extra_body") or {}), "tools": bool(payload.get("tools")),
                       "text": text,
                       "entry": (getattr(run_manager, "metadata", None) or {}).get(llms.ENDPOINT_METADATA_KEY)}
            server.requests.append(request)
            refused = refuse(request) if refuse is not None and request["summary"] else None
            if refused is not None:
                raise refused
            if request["summary"]:
                spec = server.summaries.pop(0) if len(server.summaries) > 1 else server.summaries[0]
                if isinstance(spec, Exception):
                    raise spec
                msg = AIMessage(spec.get("text", ""), response_metadata={"finish_reason": spec.get("finish", "stop")})
                usage = spec.get("usage", (0, 0, 0))
            else:
                msg = server.replies.pop(0)
                if isinstance(msg, Exception):
                    raise msg
                system = [m for m in messages if m.type == "system"]
                prompt = L.estimate_tokens(system) + L.estimate_tokens([m for m in messages if m.type != "system"])
                usage = (prompt, 600, min(server.turn_cached, prompt))
                msg.response_metadata = {"finish_reason": "tool_calls" if msg.tool_calls else "stop"}
            msg.usage_metadata = {"input_tokens": usage[0], "output_tokens": usage[1],
                                  "total_tokens": usage[0] + usage[1], "input_token_details": {"cache_read": usage[2]}}
            request["usage"] = usage
            return ChatResult(generations=[ChatGeneration(message=msg)])

        monkeypatch.setattr(ChatOpenAI, "_generate", _generate)

    def of(self, summary: bool) -> list:
        return [r for r in self.requests if r["summary"] is summary]


def registry_loop(tmp_path, **kw):
    base = dict(main_task="t", engineer_mode="loop", engineer_model="loop-entry", engineer_loop_max_tool_calls=200,
                engineer_loop_max_wall_s=600)
    base.update(kw)
    res = L.run_loop(PlanContext(**base), SYSTEM, tmp_path, 1, 1)
    return res, _events(tmp_path)


def ten_turns():
    return [turn(i, 12000) for i in range(10)] + [AIMessage("done"), AIMessage("done")]


LOOP_FIELDS = {"route": "loop", "reasoning": "long"}
SUMMARY_FIELDS = {"route": "summary", "reasoning": "short"}


# ── the summary model ────────────────────────────────────────────────────────────────────────────────────────────


def test_the_summary_model_makes_the_summary_call_and_only_it(tmp_path, monkeypatch, registry):
    """The loop runs on one entry and the summary on another: the summary request carries the summary entry's
    output limit and fields (its `extra_body` and its `summariser` fields), and every other request of the loop,
    the closing account after a budget ended it included, the loop entry's."""
    replies = [turn(i, 12000) for i in range(12)] + [AIMessage("what was done and what remains")]
    server = Server(monkeypatch, replies)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry",
                                engineer_loop_max_tool_calls=12)
    summaries, turns = server.of(True), server.of(False)
    assert res["stop"] == "tool-call budget" and res["compactions"] >= 1 and len(summaries) == res["summary_calls"]
    assert all((r["max_tokens"], r["fields"], r["tools"]) == (9000, SUMMARY_FIELDS, False)
               for r in summaries)
    assert all((r["max_tokens"], r["fields"]) == (16000, LOOP_FIELDS) for r in turns)
    assert [r["tools"] for r in turns] == [True] * 12 + [False]            # the last one is the closing account
    assert "what was done and what remains" in res["final_text"]
    start = events[0]
    assert start["model"] == "loop-entry (served-model)" == res["model"]
    assert start["summary_model"] == "summary-entry (served-model)" == res["summary_model"]
    assert start["summary_max_output"] == 9000 == res["summary_max_output"] and start["max_output"] == 16000
    assert start["summary_window"] == 65536
    assert all(e["summary_model"] == "summary-entry (served-model)" for e in comps(events, "summarised"))


def test_a_summary_on_the_loops_own_entry_is_asked_as_a_summariser(tmp_path, monkeypatch, registry):
    """The summary model may be the loop's own entry: the summary then has a client of its own, with the entry's
    output limit instead of the loop's and the fields the entry gives a summariser (the coder's, when it names
    none)."""
    server = Server(monkeypatch, ten_turns())
    registry_loop(tmp_path, engineer_loop_summary_model="loop-entry")
    assert [(r["max_tokens"], r["fields"]) for r in server.of(True)] == [(48000, LOOP_FIELDS)]
    assert all(r["max_tokens"] == 16000 for r in server.of(False))


def test_the_summariser_role_reads_its_own_fields_else_the_coders(registry):
    own = llms.chat_model("summary-entry", "summariser")
    assert own.extra_body == SUMMARY_FIELDS and own.max_tokens == 9000
    fallback = llms.chat_model("coder-fields-entry", "summariser")
    assert fallback.extra_body == {"route": "plain", "reasoning": "long"}
    coder = llms.chat_model("coder-fields-entry", "coder")
    assert fallback.temperature == coder.temperature and fallback.extra_body == coder.extra_body
    assert llms.chat_model("summary-entry", "coder").extra_body == {"route": "summary", "reasoning": "long"}


def test_the_loops_reasoning_budget_does_not_reach_a_summary_model(tmp_path, monkeypatch, registry):
    server = Server(monkeypatch, ten_turns())
    registry_loop(tmp_path, engineer_loop_summary_model="summary-entry", engineer_loop_reasoning_budget=4000)
    assert all(r["fields"] == SUMMARY_FIELDS for r in server.of(True)) and server.of(True)
    assert all(r["fields"] == {**LOOP_FIELDS, "reasoning_budget_tokens": 4000} for r in server.of(False))


def test_neither_the_loops_reasoning_budget_nor_its_cap_under_the_summary_limit_reaches_a_summary_model(
        tmp_path, monkeypatch, registry):
    """With a summary model, a summary limit and a reasoning budget of the loop together: the summary request
    carries the limit and its entry's fields, and no budget (the cap of the budget under the summary's limit is for
    a summary on the loop's own client)."""
    server = Server(monkeypatch, ten_turns())
    _, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry",
                              engineer_loop_summary_max_output_tokens=7000, engineer_loop_reasoning_budget=4000)
    assert [(r["max_tokens"], r["fields"]) for r in server.of(True)] == [(7000, SUMMARY_FIELDS)]
    assert all(r["fields"] == {**LOOP_FIELDS, "reasoning_budget_tokens": 4000} for r in server.of(False))
    assert events[0]["summary_notes"] == [] and events[0]["summary_cap"] == BASE["start"]["summary_cap"]


def test_every_call_names_its_registry_entry_in_the_run_metadata(tmp_path, monkeypatch, registry):
    """Two entries of one served model send the same model id, so a record of calls per model (a cost record keyed
    on the registry) could not tell the summary's calls from the loop's. Each registry client names its entry in
    the run metadata of its calls, a copy of the client under another limit included; the request is unchanged."""
    assert llms.chat_model("summary-entry", "summariser").metadata == {llms.ENDPOINT_METADATA_KEY: "summary-entry"}
    server = Server(monkeypatch, ten_turns())
    registry_loop(tmp_path, engineer_loop_summary_model="summary-entry",
                  engineer_loop_summary_max_output_tokens=7000)
    assert [r["entry"] for r in server.of(True)] == ["summary-entry"]
    assert server.of(False) and all(r["entry"] == "loop-entry" for r in server.of(False))
    assert {r["model"] for r in server.requests} == {"served-model"}


def no_route(request):
    """The summary entry's requests are refused, as by a proxy that has no route for the entry."""
    return RuntimeError("404 - no route for this model") if request["fields"].get("route") == "summary" else None


def turns(n):
    return [turn(i, 12000) for i in range(n)] + [AIMessage("done"), AIMessage("done")]


def test_a_summary_model_whose_requests_fail_costs_the_loop_no_history(tmp_path, monkeypatch, registry):
    """An entry that builds and whose every request is refused (no route for its id, a key or a field the server
    refuses) is found at the first compaction. That summary is asked of the loop's client instead, and after two
    such failures in a row so are the rest, without asking the summary model again: no compaction fails and no
    turn is dropped. Before, every compaction of the loop failed and at the hard limit the oldest turns went."""
    server = Server(monkeypatch, turns(24), refuse=no_route)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    assert res["compactions"] >= 3 and res["compactions_failed"] == 0 == res["history_dropped"]
    assert res["summary_fallbacks"] == res["compactions"] == events[-1]["summary_fallbacks"]
    asked = [(r["entry"], r["max_tokens"], r["fields"]) for r in server.of(True)]
    assert asked[:4] == [("summary-entry", 9000, SUMMARY_FIELDS), ("loop-entry", 16000, LOOP_FIELDS)] * 2
    assert asked[4:] and all(a == ("loop-entry", 16000, LOOP_FIELDS) for a in asked[4:])   # no longer asked
    records = comps(events, "summarised")
    assert all(e["summary_model"] == "loop-entry (served-model)" and e["error"] is None for e in records)
    marks = [e["summary_fallback"] for e in records]
    assert all(m["from"] == "summary-entry (served-model)" and "404 - no route" in m["error"] for m in marks)
    assert [m["asked"] for m in marks] == [True, True] + [False] * (len(marks) - 2)
    assert all(isinstance(m["seconds"], float) for m in marks) and marks[-1]["seconds"] == 0.0
    # the start still names the summary model, and every token is the loop model's
    assert events[0]["summary_model"] == "summary-entry (served-model)" == res["summary_model"]
    zero = dict.fromkeys(L.TOKEN_SPLIT_KEYS, 0)
    assert res["tokens_by_model"] == {"loop-entry (served-model)": res["token_split"],
                                      "summary-entry (served-model)": zero}
    assert res["summary_calls"] == res["compactions"] and res["summary_token_split"]["input"] > 0


def test_a_summary_model_that_fails_now_and_then_is_asked_again_at_the_next_summary(tmp_path, monkeypatch, registry):
    """One failed request (a timeout) sends that summary to the loop's client; the next one is the summary model's
    again, and its tokens are counted under it. Failures that are not in a row never take the summary model out of
    the loop: its first and its third request fail here, and it is still asked afterwards."""
    asked = []

    def now_and_then(request):
        if request["fields"].get("route") != "summary":
            return None
        asked.append(request)
        return TimeoutError("the request timed out") if len(asked) in (1, 3) else None

    server = Server(monkeypatch, turns(40), refuse=now_and_then)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    entries = [r["entry"] for r in server.of(True)]
    assert entries[:6] == ["summary-entry", "loop-entry", "summary-entry", "summary-entry", "loop-entry",
                           "summary-entry"]
    assert entries[6:].count("loop-entry") == 0
    records = comps(events, "summarised")
    fell = [i for i, e in enumerate(records) if "summary_fallback" in e]
    assert fell == [0, 2] and all(records[i]["summary_fallback"]["error"].startswith("TimeoutError") for i in fell)
    assert all(e["summary_model"] == ("loop-entry" if i in fell else "summary-entry") + " (served-model)"
               for i, e in enumerate(records))
    assert res["summary_fallbacks"] == 2 and res["history_dropped"] == 0 == res["compactions_failed"]
    own = res["tokens_by_model"]["summary-entry (served-model)"]
    assert own["input"] == 5000 * (len(records) - 2) and res["summary_token_split"]["input"] == 5000 * len(records)


def test_the_loops_client_makes_a_fallback_summary_under_the_summarys_output_limit(tmp_path, monkeypatch, registry):
    """`engineer_loop_summary_max_output_tokens` is the limit of the summary request whichever client makes it,
    the loop's client asked in the summary model's place included (with the loop's reasoning budget capped under
    it, as for a summary on the loop's client)."""
    server = Server(monkeypatch, ten_turns(), refuse=no_route)
    registry_loop(tmp_path, engineer_loop_summary_model="summary-entry", engineer_loop_reasoning_budget=10000,
                  engineer_loop_summary_max_output_tokens=8000)
    assert [(r["entry"], r["max_tokens"], r["fields"]) for r in server.of(True)] == [
        ("summary-entry", 8000, SUMMARY_FIELDS),
        ("loop-entry", 8000, {**LOOP_FIELDS, "reasoning_budget_tokens": 6000})]


def test_a_fallback_that_fails_too_is_a_failed_summary(tmp_path, monkeypatch, registry):
    """Both clients raise: the summary failed as any summary does (the conversation is kept and it is tried again
    later), and the record says that the loop's client was asked and why."""
    server = Server(monkeypatch, ten_turns(), summaries=[RuntimeError("the server went away")], refuse=no_route)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    failed = comps(events, "conversation kept")[0]
    assert "the server went away" in failed["error"] and "404 - no route" in failed["summary_fallback"]["error"]
    assert "summary_requests" not in failed and "summary_model" not in failed
    assert res["compactions_failed"] >= 1 and res["summary_calls"] == 0 and res["compaction_tokens"] == 0
    assert [r["entry"] for r in server.of(True)][:2] == ["summary-entry", "loop-entry"]


def test_an_unknown_summary_model_is_refused_when_the_context_is_built(registry):
    """Where a registry is set, a name that is neither one of its entries nor a model a provider serves by name
    never reaches a run."""
    with pytest.raises(ValueError) as err:
        PlanContext(main_task="t", engineer_mode="loop", engineer_loop_summary_model="summary-entri")
    message = str(err.value)
    assert "engineer_loop_summary_model" in message and "'summary-entri'" in message
    assert "summary-entry" in message and "LLM_ENDPOINTS" in message
    assert PlanContext(main_task="t", engineer_loop_summary_model="summary-entry").engineer_loop_summary_model
    for bad in ("", "  ", 3, ["summary-entry"]):
        with pytest.raises(ValueError, match="engineer_loop_summary_model"):
            PlanContext(main_task="t", engineer_loop_summary_model=bad)
    # a model a provider serves by its name needs no entry: the three families the engine reaches by name
    for served in ("gemini-any", "gpt-any", "claude-any"):
        assert llms.model_name_problem(served) is None
        assert PlanContext(main_task="t", engineer_loop_summary_model=served).engineer_loop_summary_model == served


def test_a_summary_model_that_is_no_name_is_refused_without_a_registry_too():
    """The registry is looked up only where one is set; that the setting is a name at all is checked everywhere,
    so a blank one is not read as 'no summary model' by a loop."""
    for bad in ("", "  ", 3, ["summary-entry"]):
        with pytest.raises(ValueError, match="engineer_loop_summary_model"):
            PlanContext(main_task="t", engineer_loop_summary_model=bad)
    assert PlanContext(main_task="t", engineer_loop_summary_model="summary-entry").engineer_loop_summary_model


def test_without_a_registry_an_unknown_summary_model_ends_the_run_at_the_first_loop(tmp_path, monkeypatch):
    """A context is also built where no registry is set (a tool that only reads a run's settings), so the name is
    not checked there; the loop checks it before its first model call, and the engineer node lets that error end
    the run instead of failing one attempt after another."""
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug import nodes

    c = PlanContext(main_task="t", engineer_mode="loop", engineer_loop_summary_model="summary-entry")
    model = Recorder(replies=[AIMessage("done")], seen=[], asked=[])
    monkeypatch.setattr(L, "loop_model", lambda c, m: model)
    with pytest.raises(L.LoopSettingsError, match="engineer_loop_summary_model 'summary-entry'") as err:
        L.run_loop(c, "SYSTEM", tmp_path, 1, 1)
    assert "no endpoint registry" in str(err.value) and model.seen == []
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["b"])
    eng = nodes.engineer.__wrapped__ if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer
    with pytest.raises(L.LoopSettingsError):
        eng({"step": step, "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}, SimpleNamespace(context=c))
    assert model.seen == []


def test_a_summary_model_whose_client_cannot_be_built_ends_the_run_at_the_first_loop(tmp_path, monkeypatch, registry):
    registry.add("keyless-entry", {"base_url": "http://server.invalid/v1", "key_file": str(tmp_path / "absent.key")})
    c = PlanContext(main_task="t", engineer_mode="loop", engineer_model="loop-entry",
                    engineer_loop_summary_model="keyless-entry")
    server = Server(monkeypatch, [AIMessage("done")])
    with pytest.raises(L.LoopSettingsError, match="'keyless-entry': its client cannot be built"):
        L.run_loop(c, "SYSTEM", tmp_path, 1, 1)
    assert server.requests == []


# ── the summary's output limit ───────────────────────────────────────────────────────────────────────────────────


def test_the_output_limit_reaches_the_summary_request_of_the_loops_client(tmp_path, monkeypatch, registry):
    server = Server(monkeypatch, ten_turns())
    res, events = registry_loop(tmp_path, engineer_loop_summary_max_output_tokens=7000)
    assert [(r["max_tokens"], r["fields"]) for r in server.of(True)] == [(7000, LOOP_FIELDS)]
    assert all((r["max_tokens"], r["fields"]) == (16000, LOOP_FIELDS) for r in server.of(False))
    start = events[0]
    assert start["summary_max_output"] == 7000 and start["summary_model"] == start["model"]
    assert start["summary_cap"] == BASE["start"]["summary_cap"] and start["summary_notes"] == []
    assert res["tokens_by_model"] == {"loop-entry (served-model)": res["token_split"]}


def test_the_output_limit_reaches_the_summary_request_of_a_summary_model(tmp_path, monkeypatch, registry):
    server = Server(monkeypatch, ten_turns())
    _, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry",
                              engineer_loop_summary_max_output_tokens=7000)
    assert [(r["max_tokens"], r["fields"]) for r in server.of(True)] == [(7000, {"route": "summary",
                                                                                 "reasoning": "short"})]
    assert all(r["max_tokens"] == 16000 for r in server.of(False))
    assert events[0]["summary_max_output"] == 7000


def test_the_loops_reasoning_budget_is_capped_again_under_the_summarys_limit(tmp_path, monkeypatch, registry):
    """On the loop's own client a reasoning budget is at most the output limit less a quarter of it; under a lower
    summary limit it is capped again, so a summary cannot spend its whole limit reasoning."""
    server = Server(monkeypatch, ten_turns())
    res, events = registry_loop(tmp_path, engineer_loop_reasoning_budget=10000,
                                engineer_loop_summary_max_output_tokens=8000)
    assert all(r["fields"] == {**LOOP_FIELDS, "reasoning_budget_tokens": 10000} for r in server.of(False))
    assert [(r["max_tokens"], r["fields"]) for r in server.of(True)] == [
        (8000, {**LOOP_FIELDS, "reasoning_budget_tokens": 6000})]
    # A reply that uses that budget has 2000 tokens left: the summary is asked for no more, and the start says so.
    start = events[0]
    assert start["summary_cap"] == 2000 == res["summary_cap"] and [_asked_words(r["text"]) for r in server.of(True)] \
        == [1200]
    assert len(start["summary_notes"]) == 1
    assert all(n in start["summary_notes"][0] for n in ("asked for 2000 tokens", "8000", "6000", "4402"))


def test_a_reasoning_budget_that_leaves_the_summary_its_size_lowers_nothing(tmp_path, monkeypatch, registry):
    server = Server(monkeypatch, ten_turns())
    _, events = registry_loop(tmp_path, engineer_loop_reasoning_budget=3000,
                              engineer_loop_summary_max_output_tokens=8000)
    assert [r["fields"] for r in server.of(True)] == [{**LOOP_FIELDS, "reasoning_budget_tokens": 3000}]
    assert events[0]["summary_cap"] == BASE["start"]["summary_cap"] and events[0]["summary_notes"] == []


def test_a_summary_limit_too_low_for_the_reasoning_budget_is_said_at_the_start(tmp_path, monkeypatch, registry):
    """Under a limit of 1000 tokens no reasoning budget fits (a budget leaves the answer 1024 tokens): the request
    carries a budget of one token, which the start record says, and the summary is asked for the rest."""
    server = Server(monkeypatch, ten_turns())
    _, events = registry_loop(tmp_path, engineer_loop_reasoning_budget=6000,
                              engineer_loop_summary_max_output_tokens=1000)
    assert [(r["max_tokens"], r["fields"]) for r in server.of(True)] == [
        (1000, {**LOOP_FIELDS, "reasoning_budget_tokens": 1})]
    notes = events[0]["summary_notes"]
    assert len(notes) == 2 and "reasoning budget is 1 token" in notes[0] and "=6000" in notes[0]
    assert "asked for 999 tokens" in notes[1] and events[0]["summary_cap"] == 999
    assert [_asked_words(r["text"]) for r in server.of(True)] == [599]
    # the size asked for is never under the 400 tokens a summary is always asked for
    lowest = {"max_output": 400, "chosen": True, "own": False, "reasoning": 1, "notes": []}
    ctx = PlanContext(main_task="t", engineer_loop_summary_max_output_tokens=400)
    assert L._summary_sizes(ctx, lowest, 65536, 16000, 14005, 90000)["summary_cap"] == 400


def test_a_limit_below_the_size_asked_for_lowers_the_size_asked_for(tmp_path, monkeypatch, registry):
    """A summary asked for more than its request can return would be cut at the limit every time: the size asked
    for is then the limit (the words in the prompt, the cut and the start record follow), and the start record
    says so. The limit of a summary model's entry counts the same way."""
    server = Server(monkeypatch, ten_turns())
    res, events = registry_loop(tmp_path, engineer_loop_summary_max_output_tokens=2000)
    start = events[0]
    assert start["summary_cap"] == 2000 == res["summary_cap"] and start["summary_max_output"] == 2000
    assert len(start["summary_notes"]) == 1 and "asked for 2000 tokens" in start["summary_notes"][0]
    assert "4402" in start["summary_notes"][0]
    assert [(_asked_words(r["text"]), r["max_tokens"]) for r in server.of(True)] == [(1200, 2000)]
    assert (start["compaction_trigger"], start["keep"]) == (29351, 8805)

    registry.add("small-entry", {**registry.entries["summary-entry"], "max_tokens": 3000})
    other = tmp_path / "second"
    other.mkdir()
    server = Server(monkeypatch, ten_turns())
    _, events = registry_loop(other, engineer_loop_summary_model="small-entry",
                              engineer_loop_summary_cap_tokens=3500)
    assert events[0]["summary_cap"] == 3000 and events[0]["summary_cap_tokens"] == 3500
    assert [(_asked_words(r["text"]), r["max_tokens"]) for r in server.of(True)] == [(1800, 3000)]


def test_the_loops_own_low_output_limit_changes_nothing_without_a_summary_setting(tmp_path, monkeypatch, registry):
    """As before the settings: a loop whose own output limit is under the size its summary is asked for still asks
    for that size (only a limit a summary setting chose lowers it)."""
    server = Server(monkeypatch, [turn(i, 12000) for i in range(14)] + [AIMessage("done"), AIMessage("done")])
    _, events = registry_loop(tmp_path, engineer_loop_max_output_tokens=3000)
    sizes = L.compaction_sizes(65536, 3000, events[0]["system_tokens"], 90000)
    assert events[0]["summary_cap"] == sizes["summary_cap"] > 3000 and events[0]["summary_notes"] == []
    assert all(r["max_tokens"] == 3000 for r in server.requests) and server.of(True)


def test_a_summary_model_with_too_small_a_window_is_said_at_the_start(tmp_path, monkeypatch, registry):
    registry.add("small-window-entry", {**registry.entries["summary-entry"], "context_tokens": 20000})
    Server(monkeypatch, [AIMessage("done"), AIMessage("done")])
    _, events = registry_loop(tmp_path, engineer_loop_summary_model="small-window-entry")
    notes = events[0]["summary_notes"]
    assert events[0]["summary_window"] == 20000 and len(notes) == 1 and "context window (20000 tokens" in notes[0]


def test_the_window_note_counts_the_summarys_output_limit(tmp_path, monkeypatch, registry):
    """The summary request must hold the conversation at the trigger (29351 here) and leave its output limit free.
    A window above the trigger that the entry's 9000-token limit brings under it is said; one that holds both is
    not."""
    for window, said in ((29351 + 5000, True), (29351 + 9000 + 1000, False)):
        registry.add("window-entry", {**registry.entries["summary-entry"], "context_tokens": window})
        run_dir = tmp_path / str(window)
        run_dir.mkdir()
        Server(monkeypatch, [AIMessage("done"), AIMessage("done")])
        _, events = registry_loop(run_dir, engineer_loop_summary_model="window-entry")
        notes = events[0]["summary_notes"]
        assert events[0]["compaction_trigger"] == 29351 and events[0]["summary_window"] == window
        assert (len(notes) == 1 and f"leaves {window - 10000} tokens" in notes[0]) if said else notes == []


def test_a_summary_limit_the_loops_window_cannot_hold_is_said_at_the_start(tmp_path, monkeypatch, registry):
    """The same check on the loop's own client, where only a summary limit above the loop's can fail it: a limit
    larger than the window is sent as it is and the start record says that the request may not fit."""
    server = Server(monkeypatch, [AIMessage("done"), AIMessage("done")])
    _, events = registry_loop(tmp_path, engineer_loop_summary_max_output_tokens=100000)
    notes = events[0]["summary_notes"]
    assert len(notes) == 1 and "the loop model's context window (65536 tokens" in notes[0]
    assert "summary_window" not in events[0] and events[0]["summary_max_output"] == 100000
    assert all(r["max_tokens"] == 16000 for r in server.of(False))


# ── a reply cut at the output limit ──────────────────────────────────────────────────────────────────────────────


def test_a_reply_cut_at_the_output_limit_is_used_and_marked(tmp_path, monkeypatch):
    """A summary with text that ended at the output limit, shorter than the size asked for: its text is used (a
    second call would cost as much again), the note that a summary was cut is appended, and the compaction record
    and the end record say what happened."""
    cut_text = "## Objective\n- the step's result\n\n## Decisions\n- the first choice, and the sec"

    def cut():
        return AIMessage(cut_text, response_metadata={"finish_reason": "length"},
                         usage_metadata={"input_tokens": 30000, "output_tokens": 2000, "total_tokens": 32000})

    replies = [turn(i, 12000) for i in range(10)] + [AIMessage("done"), AIMessage("done")]
    res, model, events = fake_loop(tmp_path, monkeypatch, replies, model_kw={"summary_reply": cut})
    rec = comps(events, "summarised")[0]
    assert rec["summary"] == cut_text + "\n" + CUT_NOTE
    assert rec["summary_cut_at_output_limit"] is True and rec["summary_finish"] == "length"
    assert rec["summary_cut_at_cap"] is False and rec["summary_retry"] is False
    assert res["summary_output_cuts"] == 1 == events[-1]["summary_output_cuts"] and res["compactions"] == 1
    after = [m for msgs in model.seen[rec["at_model_call"] - 1:] for m in msgs if cut_text in str(m.content)]
    assert after and all(CUT_NOTE in str(m.content) for m in after)


def test_a_complete_reply_gets_no_note_and_no_mark(tmp_path, monkeypatch):
    def whole():
        return AIMessage("## Objective\n- all of it", response_metadata={"finish_reason": "stop"})

    replies = [turn(i, 12000) for i in range(10)] + [AIMessage("done"), AIMessage("done")]
    res, _, events = fake_loop(tmp_path, monkeypatch, replies, model_kw={"summary_reply": whole})
    rec = comps(events, "summarised")[0]
    assert rec["summary"] == "## Objective\n- all of it" and rec["summary_finish"] == "stop"
    assert rec["summary_cut_at_output_limit"] is False and res["summary_output_cuts"] == 0


def test_a_reply_past_its_size_and_cut_at_the_output_limit_keeps_one_note(tmp_path, monkeypatch):
    long_reply = "- a line of the summary\n" * 2000

    def cut():
        return AIMessage(long_reply, response_metadata={"finish_reason": "length"})

    replies = [turn(i, 12000) for i in range(10)] + [AIMessage("done"), AIMessage("done")]
    _, _, events = fake_loop(tmp_path, monkeypatch, replies, model_kw={"summary_reply": cut},
                             engineer_loop_summary_cap_tokens=1000)
    rec = comps(events, "summarised")[0]
    assert rec["summary"] == long_reply.strip()[:3000] + "\n" + CUT_NOTE
    assert rec["summary_cut_at_cap"] is True and rec["summary_cut_at_output_limit"] is True


# ── the empty-answer retry ───────────────────────────────────────────────────────────────────────────────────────


def test_both_requests_of_an_empty_answer_retry_are_counted_and_recorded(tmp_path, monkeypatch, registry):
    """The first summary reply is empty (the whole output limit spent before the answer began) and the registry
    client asks once more with its `no_thinking` fields. The first reply's 39,000 tokens were in no count; now both
    requests are in the token budget, in `compaction_tokens` and in the compaction record, each with its seconds.
    The retry stays one summary call for the ceiling on model calls."""
    summaries = [{"text": "", "finish": "length", "usage": (30000, 9000, 0)},
                 {"text": "## Objective\n- the summary", "finish": "stop", "usage": (30040, 1500, 0)}]
    server = Server(monkeypatch, ten_turns(), summaries)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    first, second = server.of(True)
    assert first["fields"] == SUMMARY_FIELDS
    assert second["fields"] == {"route": "summary", "reasoning": "off"} and llms._EMPTY_NOTE in second["text"]
    rec = comps(events, "summarised")[0]
    assert rec["summary"] == "## Objective\n- the summary" and rec["summary_retry"] is True
    assert rec["summary_finish"] == "stop" and rec["summary_cut_at_output_limit"] is False
    assert [(r["retry"], r["finish"], r["tokens"]["input"], r["tokens"]["output"]) for r in rec["summary_requests"]] \
        == [(False, "length", 30000, 9000), (True, "stop", 30040, 1500)]
    assert all(isinstance(r["seconds"], float) and r["seconds"] >= 0 for r in rec["summary_requests"])
    turns = sum(r["usage"][0] + r["usage"][1] for r in server.of(False))
    assert res["compaction_tokens"] == 39000 + 31540
    assert res["tokens"] == res["budget_tokens"] == turns + 39000 + 31540
    assert res["summary_calls"] == 1 and res["summary_retries"] == 1 == events[-1]["summary_retries"]
    assert res["summary_token_split"]["input"] == 60040 and res["summary_token_split"]["output"] == 10500


def test_the_first_reply_is_counted_when_the_retry_fails(tmp_path, monkeypatch, registry):
    """The retry raises: the summary failed and the conversation is kept, and the tokens of the empty first reply,
    which the server did produce, are counted and recorded with the failure."""
    summaries = [{"text": "", "finish": "length", "usage": (30000, 9000, 0)}, RuntimeError("the server went away"),
                 {"text": "## Objective\n- the summary", "usage": (100, 10, 0)}]
    Server(monkeypatch, ten_turns(), summaries)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    failed = comps(events, "conversation kept")[0]
    assert "the server went away" in failed["error"] and failed["summary_retry"] is True
    assert [(r["retry"], r["finish"]) for r in failed["summary_requests"]] == [(False, "length")]
    assert failed["summary_cut_at_output_limit"] is True and failed["summary_model"] == "summary-entry (served-model)"
    assert res["compactions_failed"] == 1 and res["compaction_tokens"] >= 39000 and res["summary_retries"] == 1
    # The summary model did reply, so this is a failed summary as on the loop's client, not a model to replace.
    assert "summary_fallback" not in failed and res["summary_fallbacks"] == 0


def test_two_empty_replies_are_a_failed_summary_with_both_counted(tmp_path, monkeypatch, registry):
    summaries = [{"text": "", "finish": "length", "usage": (30000, 9000, 0)},
                 {"text": "", "finish": "length", "usage": (30040, 9000, 0)},
                 {"text": "## Objective\n- the summary", "usage": (100, 10, 0)}]
    Server(monkeypatch, ten_turns(), summaries)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    failed = comps(events, "conversation kept")[0]
    assert failed["error"] == "the summary call returned no text" and failed["summary_retry"] is True
    assert len(failed["summary_requests"]) == 2 and failed["summary_cut_at_output_limit"] is True
    assert res["compaction_tokens"] >= 39000 + 39040 and res["summary_retries"] == 1
    assert "summary_fallback" not in failed and res["summary_fallbacks"] == 0     # it replied: not a model to replace


def test_a_compaction_that_makes_no_summary_call_records_none(tmp_path, monkeypatch, registry):
    """After a failed summary the next compactions wait some calls before asking again. Such a record carries no
    summary call: not the fields of the failed call before it."""
    summaries = [{"text": "", "finish": "length", "usage": (30000, 9000, 0)},
                 {"text": "", "finish": "length", "usage": (30040, 9000, 0)},
                 {"text": "## Objective\n- the summary", "usage": (100, 10, 0)}]
    replies = [turn(i, 12000) for i in range(8)] + [turn(i, 1500) for i in range(8, 16)] \
        + [AIMessage("done"), AIMessage("done")]
    Server(monkeypatch, replies, summaries)
    _, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    kept = comps(events, "conversation kept")
    assert len(kept) == 2 and "summary_requests" in kept[0] and "not retried yet" in kept[1]["error"]
    assert not [k for k in kept[1] if k.startswith("summary_")]
    assert comps(events, "summarised")[0]["summary_retry"] is False


def test_invoke_recorded_gives_every_reply_of_a_registry_client(monkeypatch):
    from langchain_openai import ChatOpenAI

    replies = [("", "length"), ("the answer", "stop")]

    def invoke(self, input, config=None, **kwargs):
        text, reason = replies.pop(0)
        if text is None:
            raise RuntimeError("the server went away")
        if not text:
            time.sleep(0.05)                # the reply that is asked again took its time, which is recorded
        return AIMessage(text, response_metadata={"finish_reason": reason})

    monkeypatch.setattr(ChatOpenAI, "invoke", invoke)
    client = llms._compat_model("an-entry", {"base_url": "http://server.invalid/v1", "max_tokens": 100}, 0.2)
    calls: list = []
    out = llms.invoke_recorded(client, [HumanMessage("summarise")], calls)
    assert out.text == "the answer" and [(c["reply"].text, c["retry"]) for c in calls] == [("", False),
                                                                                           ("the answer", True)]
    assert calls[0]["seconds"] >= 0.05 > calls[1]["seconds"] >= 0
    replies[:] = [("", "length"), (None, None)]
    calls = []
    with pytest.raises(RuntimeError):
        llms.invoke_recorded(client, "summarise", calls)
    assert [(c["reply"].text, c["retry"]) for c in calls] == [("", False)]
    replies[:] = [("at once", "stop")]
    assert client.invoke("summarise").text == "at once"                     # `invoke` itself is as before
    # any other client: one request, one record
    calls = []
    other = Provider(replies=[AIMessage("plain")], seen=[])
    assert llms.invoke_recorded(other, "question", calls).text == "plain" and len(calls) == 1
    assert calls[0]["retry"] is False


# ── the token budget and the tokens per model ────────────────────────────────────────────────────────────────────


def test_the_budget_counts_the_summary_model_and_the_record_splits_the_tokens_by_model(tmp_path, monkeypatch, registry):
    """The summary's tokens count in the loop's token budget whichever entry made the call, a cache read at its
    weight on either; the end record gives every token of the loop by the model that was asked, and the parts add
    up to the totals."""
    summaries = [{"text": "## Objective\n- the summary", "finish": "stop", "usage": (30000, 1500, 20000)}]
    server = Server(monkeypatch, ten_turns(), summaries, turn_cached=14000)
    res, events = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry",
                                engineer_loop_cache_read_weight=0.25)

    def budget(requests):
        return sum(i - c + int(round(0.25 * c)) + o for i, o, c in (r["usage"] for r in requests))

    def split(requests):
        usage = [r["usage"] for r in requests]
        return {"input": sum(u[0] for u in usage), "fresh_input": sum(u[0] - u[2] for u in usage),
                "cache_read": sum(u[2] for u in usage), "output": sum(u[1] for u in usage), "reasoning": 0}

    turns, summary_requests = server.of(False), server.of(True)
    assert len(summary_requests) == res["compactions"] == 1
    assert res["tokens"] == sum(r["usage"][0] + r["usage"][1] for r in server.requests)
    assert res["budget_tokens"] == budget(turns) + budget(summary_requests) < res["tokens"]
    assert res["compaction_tokens"] == 31500 and res["summary_token_split"] == split(summary_requests)
    by_model = res["tokens_by_model"]
    assert by_model == {"loop-entry (served-model)": split(turns), "summary-entry (served-model)": split(summary_requests)}
    assert {k: sum(part[k] for part in by_model.values()) for k in res["token_split"]} == res["token_split"]
    assert events[-1]["tokens_by_model"] == by_model


def test_the_summary_models_tokens_can_end_the_loop_on_its_token_budget(tmp_path, monkeypatch, registry):
    summaries = [{"text": "## Objective\n- the summary", "usage": (500000, 1000, 0)}]
    replies = [turn(i, 12000) for i in range(12)] + [AIMessage("account") for _ in range(3)]
    Server(monkeypatch, replies, summaries)
    res, _ = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry",
                           engineer_loop_max_tokens=600000)
    assert res["stop"] == "token budget" and res["compactions"] >= 1
    assert res["tokens_by_model"]["summary-entry (served-model)"]["input"] == 500000


def test_the_summary_records_reach_the_timing_file(tmp_path, monkeypatch, registry):
    from cmbagent_lg.workflow import run_timing as T

    summaries = [{"text": "", "finish": "length", "usage": (30000, 9000, 0)},
                 {"text": "## Objective\n- the summary", "finish": "stop", "usage": (30040, 1500, 0)}]
    Server(monkeypatch, ten_turns(), summaries)
    res, _ = registry_loop(tmp_path, engineer_loop_summary_model="summary-entry")
    T.loop_done(PlanContext(main_task="t", engineer_mode="loop"), str(tmp_path), 1, 1, res)
    loop = json.loads((tmp_path / "logs" / "timing.json").read_text())["steps"]["1"]["loops"][0]
    assert loop["summary_model"] == "summary-entry (served-model)" and loop["summary_retries"] == 1
    assert loop["summary_token_split"] == res["summary_token_split"] and loop["compaction_tokens"] == 70540
    assert loop["summary_fallbacks"] == 0 == loop["summary_output_cuts"]


def test_the_steps_totals_add_the_tokens_by_model_and_the_summary_counts():
    """A step can take several loops: its totals (`loop_totals` in the step's outcome) carry the tokens by model
    and the summary counts summed over them, and nothing new for a loop result without them."""
    from cmbagent_lg.self_debug.nodes import _add_loop_totals

    one = {"model_calls": 3, "summary_retries": 1, "summary_output_cuts": 0, "summary_fallbacks": 2,
           "tokens_by_model": {"loop": {"input": 100, "output": 10}, "summary": {"input": 40, "output": 4}}}
    two = {"model_calls": 2, "summary_retries": 2, "summary_output_cuts": 1, "summary_fallbacks": 0,
           "tokens_by_model": {"loop": {"input": 50, "output": 5}, "other": {"input": 7, "output": 1}}}
    first = _add_loop_totals(None, one)
    total = _add_loop_totals(first, two)
    assert total["tokens_by_model"] == {"loop": {"input": 150, "output": 15}, "summary": {"input": 40, "output": 4},
                                        "other": {"input": 7, "output": 1}}
    assert (total["summary_retries"], total["summary_output_cuts"], total["summary_fallbacks"]) == (3, 1, 2)
    assert first["tokens_by_model"]["loop"] == {"input": 100, "output": 10}          # the earlier totals are not edited
    plain = _add_loop_totals(None, {"model_calls": 2})
    assert not [k for k in plain if k.startswith("summary_") and k != "summary_calls"] and "tokens_by_model" not in plain
