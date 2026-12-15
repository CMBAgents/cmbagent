"""A reply with status 200 whose body is not JSON is sent once more (`llms.body_not_json`, the registry client's
`_generate`). One gateway returned 22 bytes and no usage, and the loop's call raised JSONDecodeError, which ended its
attempt. The resend covers every call of a registry model: the loop's (tools bound), plain and structured calls, and
the review's single attempts (`invoke_once`). A second such reply raises as before. The upstream is a stub transport;
no network.

    PYTHONPATH=. python -m pytest tests/test_non_json_reply.py
"""

import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import cmbagent_lg.llms as llms

OK = {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
      "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
      "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(llms, "NON_JSON_RETRY_PAUSE_S", 0.0)


def _client(replies):
    seen = []

    def handler(request):
        seen.append(request)
        body = replies.pop(0)
        return httpx.Response(200, content=body if isinstance(body, bytes) else json.dumps(body).encode(),
                              headers={"content-type": "application/json"})

    cls = type(llms._compat_model("stub-model", {"base_url": "http://stub.invalid/v1"}, 0.2, "coder"))
    m = cls(model="m", api_key="x", base_url="http://stub.invalid/v1", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return m, seen


def test_a_non_json_200_is_sent_once_more(capsys):
    m, seen = _client([b"\n\n  idle  \n\n", OK])
    assert m.invoke("hi").content == "hello" and len(seen) == 2
    assert "not JSON" in capsys.readouterr().err


def test_a_second_non_json_200_raises_as_before():
    m, seen = _client([b"", b"   "])
    with pytest.raises(json.JSONDecodeError):
        m.invoke("hi")
    assert len(seen) == 2


def test_the_loops_tool_calls_and_the_reviews_single_attempt_are_covered():
    from langchain_core.tools import tool

    @tool
    def probe(x: int) -> int:
        """A probe."""
        return x

    m, seen = _client([b"x", OK])
    assert m.bind_tools([probe]).invoke("hi").content == "hello" and len(seen) == 2
    m, seen = _client([b"x", OK])
    assert llms.invoke_once(m, "hi").content == "hello" and len(seen) == 2


def test_a_json_error_of_our_own_code_is_not_a_body_that_is_not_json():
    try:
        json.loads("{not json")
    except json.JSONDecodeError as e:
        assert llms.body_not_json(e) is False
    assert llms.body_not_json(ValueError("x")) is False
