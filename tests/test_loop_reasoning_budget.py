"""`engineer_loop_reasoning_budget` through each client's own thinking control (`loop_engineer.reasoning_control`),
and the loop's output limit on a Gemini client (`max_output_tokens`, which `max_tokens` did not reach: a Gemini loop
called directly replied with 16,351 tokens under a stated limit of 16,000). None changes nothing but the output
limit; N is capped at the output limit less a quarter of it, so a reply cannot spend the whole limit reasoning.
No network: the clients are built and never called.

    PYTHONPATH=. python -m pytest tests/test_loop_reasoning_budget.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import cmbagent_lg.llms as llms
from cmbagent_lg.self_debug import loop_engineer as L

from test_loop_engineer import ctx  # noqa: E402


def _use(monkeypatch, client, registry=None):
    monkeypatch.setattr(llms, "chat_model", lambda model=None, role="generator", thinking_level=None: client)
    monkeypatch.setattr(llms, "endpoints", lambda: registry or {})


def _compat(**kw):
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(model="m", api_key="x", base_url="http://127.0.0.1:1/v1", max_tokens=32000, **kw)


def test_the_budget_is_capped_below_the_output_limit(monkeypatch):
    _use(monkeypatch, _compat(extra_body={"other": 1}))
    m = L.loop_model(ctx(engineer_loop_reasoning_budget=20000), 16000)
    assert m.max_tokens == 16000 and m.extra_body == {"other": 1, "reasoning_budget_tokens": 12000}


def test_a_nested_gateway_budget_field_is_set_where_it_is(monkeypatch):
    _use(monkeypatch, _compat(extra_body={"reasoning": {"max_tokens": 30000, "exclude": True}}))
    m = L.loop_model(ctx(engineer_loop_reasoning_budget=6000), 16000)
    assert m.extra_body == {"reasoning": {"max_tokens": 6000, "exclude": True}}
    off = L.loop_model(ctx(engineer_loop_reasoning_budget=0), 16000)
    assert off.extra_body == {"reasoning": {"exclude": True}}


def test_the_registry_names_the_field(monkeypatch):
    _use(monkeypatch, _compat(extra_body={"chat_template_kwargs": {"enable_thinking": True}}),
         {"m": {"base_url": "http://127.0.0.1:1/v1", "reasoning_budget_field": "chat_template_kwargs.thinking_budget"}})
    m = L.loop_model(ctx(engineer_model="m", engineer_loop_reasoning_budget=4000), 16000)
    assert m.extra_body == {"chat_template_kwargs": {"enable_thinking": True, "thinking_budget": 4000}}


def test_gemini_gets_its_output_limit_and_a_thinking_budget(monkeypatch):
    from langchain_google_genai import ChatGoogleGenerativeAI

    _use(monkeypatch, ChatGoogleGenerativeAI(model="gemini-3-flash", google_api_key="x", thinking_level="high"))
    plain = L.loop_model(ctx(), 16000)
    assert plain.max_output_tokens == 16000 and plain.thinking_level == "high" and plain.thinking_budget is None
    m = L.loop_model(ctx(engineer_loop_reasoning_budget=8000), 16000)
    assert m.max_output_tokens == 16000 and m.thinking_budget == 8000 and m.thinking_level is None
    assert L.reasoning_control(ctx(engineer_loop_reasoning_budget=0), m, 16000) == ({}, "left as it is")


def test_anthropic_gets_extended_thinking(monkeypatch):
    from langchain_anthropic import ChatAnthropic

    _use(monkeypatch, ChatAnthropic(model="claude-x", api_key="x", temperature=0.2))
    m = L.loop_model(ctx(engineer_loop_reasoning_budget=500), 16000)
    assert m.max_tokens == 16000 and m.thinking == {"type": "enabled", "budget_tokens": 1024}
    assert m.temperature is None


def test_openais_own_api_is_left_as_it_is(monkeypatch):
    from langchain_openai import ChatOpenAI

    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    base = ChatOpenAI(model="gpt-x", api_key="x")
    _use(monkeypatch, base)
    m = L.loop_model(ctx(engineer_loop_reasoning_budget=8000), 16000)
    assert m.max_tokens == 16000 and m.extra_body is None
    upd, how = L.reasoning_control(ctx(engineer_loop_reasoning_budget=8000), base, 16000)
    assert upd == {} and how.startswith("not applied")


def test_none_changes_nothing_but_the_output_limit(monkeypatch):
    _use(monkeypatch, _compat(extra_body={"reasoning_budget_tokens": 8000}))
    m = L.loop_model(ctx(), 16000)
    assert m.extra_body == {"reasoning_budget_tokens": 8000} and m.max_tokens == 16000
    assert L.reasoning_control(ctx(), m, 16000) == ({}, "none")


def test_the_transcript_says_what_was_done(tmp_path, monkeypatch):
    import json

    from test_loop_engineer import run

    from langchain_core.messages import AIMessage

    run(tmp_path, monkeypatch, [AIMessage("nothing to do"), AIMessage("nothing")], engineer_loop_reasoning_budget=4000)
    start = json.loads((tmp_path / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()[0])
    assert start["reasoning_budget"] == 4000 and "reasoning_control" in start
