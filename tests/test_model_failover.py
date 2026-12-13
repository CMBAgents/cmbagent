"""Fast failover from a model whose endpoint is not reached (`llms.breaker_admit`, `llms.breaker_report`,
`workflow/review.py`).

In three benchmark jobs every independent review's configured model (a gateway entry) failed with "Connection
error.", was sent again twice after 30 s pauses, and only then the fallback answered: about 70 s lost per review
call, 36 times. The gateway stays the primary; when it is not reached, a process-wide breaker per endpoint sends
calls that have a fallback to it at once, and after a cool-down one call probes the endpoint again. An HTTP error with
a status and a read timeout are not "not reached". Without a fallback nothing changes. Every switch is recorded: the
review's `failover` and `verdict_model`, the round's `configured_models`, `verdict_models` and `failovers`, and
`logs/model_failover.jsonl`. No network: errors come from the real SDK over a stub transport, models are scripted.

    PYTHONPATH=. python -m pytest tests/test_model_failover.py
"""

import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import cmbagent_lg.llms as llms
from cmbagent_lg.workflow import review

from test_workflow import ENG, NO_FINDING, _Scripted, _models, _reply, _run_dir, _state, ctx  # noqa: E402


def _sdk_error(handler):
    """The exception the openai SDK raises for a request whose transport does `handler` (no network)."""
    import httpx
    import openai

    client = openai.OpenAI(base_url="http://stub.invalid/v1", api_key="x", max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    except Exception as e:  # noqa: BLE001
        return e
    raise AssertionError("the stub transport did not fail")


def _raise(exc):
    def handler(request):
        raise exc
    return handler


def test_what_counts_as_not_reached():
    import httpx

    refused = _sdk_error(_raise(httpx.ConnectError("[Errno 111] Connection refused")))
    connect_timeout = _sdk_error(_raise(httpx.ConnectTimeout("timed out connecting")))
    read_timeout = _sdk_error(_raise(httpx.ReadTimeout("the generation is still running")))
    status_503 = _sdk_error(lambda r: httpx.Response(503, json={"error": {"message": "overloaded"}}))
    status_401 = _sdk_error(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}}))
    assert "ConnectError" in llms.connection_failure(refused)
    assert "ConnectTimeout" in llms.connection_failure(connect_timeout)
    assert llms.connection_failure(read_timeout) is None
    assert llms.connection_failure(status_503) is None and llms.connection_failure(status_401) is None
    assert llms.connection_failure(ConnectionRefusedError("refused"))
    import socket
    assert llms.connection_failure(socket.gaierror("name or service not known"))
    assert llms.connection_failure(ValueError("schema")) is None


def test_the_breaker_opens_probes_once_and_closes(monkeypatch):
    monkeypatch.setattr(llms, "endpoints", lambda: {"gw": {"base_url": "http://gw/v1/"},
                                                     "gw-2": {"base_url": "http://gw/v1"},
                                                     "other": {"base_url": "http://other/v1"}})
    assert llms.breaker_admit("gw", 300)[0] == "closed"
    assert llms.breaker_report("gw", ConnectionRefusedError("refused"))
    state, info = llms.breaker_admit("gw-2", 300)          # another model on the same endpoint
    assert state == "open" and info["endpoint"] == "http://gw/v1" and "refused" in info["error"]
    assert llms.breaker_admit("other", 300)[0] == "closed"
    time.sleep(0.06)
    assert llms.breaker_admit("gw", 0.05)[0] == "probe"     # the cool-down is over: one probe
    assert llms.breaker_admit("gw", 0.05)[0] == "open"      # the others wait for its answer
    llms.breaker_report("gw", ConnectionResetError("reset"))   # the probe failed: open again
    assert llms.breaker_state("gw")["http://gw/v1"]["opened"] == 2
    assert llms.breaker_admit("gw", 300)[0] == "open"
    time.sleep(0.06)
    assert llms.breaker_admit("gw", 0.05)[0] == "probe"
    llms.breaker_report("gw")                               # the probe was answered
    assert llms.breaker_admit("gw", 300)[0] == "closed"


def test_an_http_error_or_a_read_timeout_closes_rather_than_opens(monkeypatch):
    import httpx

    llms.breaker_report("gemini-x", ConnectionRefusedError("refused"))
    assert llms.breaker_admit("gemini-x", 0)[0] == "probe"
    llms.breaker_report("gemini-x", _sdk_error(_raise(httpx.ReadTimeout("slow"))))
    assert llms.breaker_admit("gemini-x", 300)[0] == "closed"


def test_a_lost_probe_does_not_hold_the_breaker_forever(monkeypatch):
    llms.breaker_report("gemini-x", ConnectionRefusedError("refused"))
    time.sleep(0.06)
    assert llms.breaker_admit("gemini-x", 0.05)[0] == "probe"     # its caller never reports
    assert llms.breaker_admit("gemini-x", 0.05)[0] == "open"
    time.sleep(0.06)
    assert llms.breaker_admit("gemini-x", 0.05)[0] == "probe"     # lost after another cool-down


def test_many_threads_share_one_breaker():
    llms.breaker_report("gemini-x", ConnectionRefusedError("refused"))
    time.sleep(0.02)
    results, barrier = [], threading.Barrier(40)

    def worker():
        barrier.wait()
        results.append(llms.breaker_admit("gemini-x", 0.01)[0])

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("probe") == 1 and results.count("open") == 39

    # Reports from many threads at once keep the record consistent: one opening per failure while closed.
    llms.breaker_reset()
    ts = [threading.Thread(target=llms.breaker_report, args=("gemini-x", ConnectionResetError("reset")))
          for _ in range(40)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert llms.breaker_state("gemini-x")["provider:google"]["opened"] == 1


@pytest.fixture(autouse=True)
def _two_endpoints(monkeypatch):
    """The scripted review model and its fallback are served by two endpoints, as in a run."""
    real = llms.endpoint_key
    monkeypatch.setattr(llms, "endpoint_key", lambda m: {"rev": "http://gateway/v1", "fb": "http://other/v1"}.get(
        m, real(m)))


def _down():
    import httpx

    return _sdk_error(_raise(httpx.ConnectError("Connection refused")))


def test_a_review_whose_model_is_not_reached_goes_to_the_fallback_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(llms, "TRANSIENT_RETRY_PAUSE_S", 30.0)       # a resend would cost 30 s
    rev = _Scripted(_down())
    fb = _Scripted(_reply(NO_FINDING), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev, fb=fb)
    wd = _run_dir(tmp_path)
    c = ctx(review_model="rev", review_fallback_model="fb")
    t0 = time.time()
    first = review.review_once(wd, c)
    assert time.time() - t0 < 10
    assert first["verdict"] == "ok" and first["model"] == "rev" and first["verdict_model"] == "fb"
    a = first["attempt_records"]
    assert a[0]["kind"] == "configured" and a[0]["requests"] == 1 and a[0]["unreachable"]
    assert "fallback model answers" in a[0]["not_resent"] and a[1]["kind"] == "fallback"
    assert first["failover"]["asked"] == "rev" and first["failover"]["used"] == "fb"
    # The next review does not call the configured model at all while the breaker is open.
    second = review.review_once(wd, c)
    assert second["attempt_records"][0]["failure"] == "skipped" and second["attempt_records"][0]["requests"] == 0
    assert second["verdict_model"] == "fb" and "circuit open" in second["failover"]["why"]
    assert rev.replies == []                                           # asked once in all
    lines = [json.loads(x) for x in (wd / "logs" / "model_failover.jsonl").read_text().splitlines()]
    assert [(x["asked"], x["used"], x["role"]) for x in lines] == [("rev", "fb", "reviewer")] * 2


def test_after_the_cool_down_the_primary_answers_again(tmp_path, monkeypatch):
    rev = _Scripted(_down(), _reply(NO_FINDING))
    fb = _Scripted(_reply(NO_FINDING))
    _models(monkeypatch, rev=rev, fb=fb)
    wd = _run_dir(tmp_path)
    c = ctx(review_model="rev", review_fallback_model="fb", model_breaker_cooldown_s=0.05)
    review.review_once(wd, c)
    time.sleep(0.06)
    again = review.review_once(wd, c)
    assert again["verdict_model"] == "rev" and "failover" not in again
    assert again["breaker_probe"]["answered"] is True
    assert llms.breaker_admit("rev", 300)[0] == "closed"


def test_without_a_fallback_the_resends_are_as_before(tmp_path, monkeypatch, fast_resends_):
    rev = _Scripted(_down(), _down(), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev)
    wd = _run_dir(tmp_path)
    c = ctx(review_model="rev", engineer_model="rev")                  # the fallback would be the review model
    rec = review.review_once(wd, c)
    a = rec["attempt_records"][0]
    assert rec["verdict_model"] == "rev" and [r["after"] for r in a["resends"]] == ["connection", "connection"]
    assert "failover" not in rec


def test_an_http_error_is_not_a_failover(tmp_path, monkeypatch, fast_resends_):
    import httpx

    busy = _sdk_error(lambda r: httpx.Response(503, json={"error": {"message": "overloaded"}}))
    rev = _Scripted(busy, _reply(NO_FINDING))
    fb = _Scripted(_reply(NO_FINDING))
    _models(monkeypatch, rev=rev, fb=fb)
    rec = review.review_once(_run_dir(tmp_path), ctx(review_model="rev", review_fallback_model="fb"))
    assert rec["verdict_model"] == "rev" and "failover" not in rec
    assert rec["attempt_records"][0]["resends"][0]["after"] == "server_error"


def test_the_round_record_names_configured_and_answering_models(tmp_path, monkeypatch):
    rev = _Scripted(_down())
    fb = _Scripted(_reply(NO_FINDING), _reply(NO_FINDING))
    _models(monkeypatch, rev=rev, fb=fb)
    wd = _run_dir(tmp_path)
    c = ctx(review_model="rev", review_fallback_model="fb", review_samples=2)
    review.independent_review(_state(wd, [ENG]), SimpleNamespace(context=c))
    rec = json.loads((wd / "logs" / "review_round_1.json").read_text())
    assert rec["configured_models"] == ["rev"] and rec["verdict_models"] == ["fb"]
    assert len(rec["failovers"]) == 2 and all(f["used"] == "fb" for f in rec["failovers"])


@pytest.fixture
def fast_resends_(monkeypatch):
    monkeypatch.setattr(llms, "TRANSIENT_RETRY_PAUSE_S", 0.01)
    monkeypatch.setattr(review, "RESEND_MIN_PAUSE_S", 0.01)
