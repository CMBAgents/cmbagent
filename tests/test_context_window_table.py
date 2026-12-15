"""The context window of a model called directly, outside the endpoint registry: a small table of the providers'
documented windows by model family name (`llms.KNOWN_CONTEXT_WINDOWS`) comes before the 65,536-token fallback. A
Gemini loop called directly used to get that fallback with a 1M-token window and compacted 627 times in one run.
Order: the registry's `context_tokens`; `engineer_loop_context_tokens` set to another value than its default; the
table; the default. No network.

    PYTHONPATH=. python -m pytest tests/test_context_window_table.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import cmbagent_lg.llms as llms
from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug import loop_engineer as L


@pytest.fixture
def registry(monkeypatch):
    reg = {"open-model": {"base_url": "http://127.0.0.1:1/v1", "context_tokens": 131072},
           "gemini-relay": {"base_url": "http://127.0.0.1:1/v1"}}
    monkeypatch.setattr(llms, "endpoints", lambda: reg)
    return reg


@pytest.mark.parametrize("name,tokens", [
    ("gemini-3.8-flash", 1_048_576), ("gemini-2.5-pro", 1_048_576), ("gemini-4-neon", 1_048_576),
    ("gemini-1.5-pro-002", 2_097_152), ("models/gemini-2.0-flash", 1_048_576),
    ("gpt-4.1-mini", 1_047_576), ("gpt-5-mini", 272_000), ("gpt-4o", 128_000), ("o1-mini", 128_000),
    ("o3-mini", 200_000), ("o4-mini", 200_000), ("claude-sonnet-4-5", 200_000), ("claude-3-5-haiku", 200_000),
    ("kimi-k3", None), ("gemini-1.0-pro", None),
])
def test_known_windows(registry, name, tokens):
    assert llms.known_context_window(name) == tokens


def test_a_registry_model_is_not_looked_up(registry):
    assert llms.known_context_window("gemini-relay") is None and llms.known_context_window("open-model") is None


def ctx(**kw):
    return PlanContext(main_task="t", engineer_mode="loop", **kw)


def test_order_registry_setting_table_default(registry):
    assert L.context_window(ctx(engineer_model="open-model")) == 131072
    assert L.context_window(ctx(engineer_model="gemini-relay")) == 65536        # registry entry without a window
    assert L.context_window(ctx(engineer_model="gemini-3.8-flash")) == 1_048_576
    assert L.context_window(ctx(engineer_model="gemini-3.8-flash", engineer_loop_context_tokens=30000)) == 30000
    assert L.context_window(ctx(engineer_model="kimi-k3")) == 65536
    assert L.context_window(ctx(), "claude-opus-4-1") == 200_000
    assert L.context_window(ctx()) == llms.known_context_window(llms._DEFAULT_MODEL)  # the default engineer


def test_a_large_window_leaves_compaction_to_compact_at(registry):
    small = L.compaction_sizes(65536, 16000, 40000, 90000)
    large = L.compaction_sizes(L.context_window(ctx(engineer_model="gemini-3.8-flash")), 16000, 40000, 90000)
    assert small["trigger"] < 8000 and large["trigger"] == 50000
