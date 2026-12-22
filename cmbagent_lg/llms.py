"""Model factory.

`chat_model(model, role)` builds a LangChain chat model. A model listed in the endpoint
registry (below) is served by an OpenAI-compatible endpoint; otherwise the provider is
inferred from the model name (gemini-* → Google, gpt-*/o[1-4]* → OpenAI, claude-* →
Anthropic). The role (`generator` / `coder` / `critic` / `reviewer` / `summariser` / `formatter` / `classifier`) sets
temperature and, for Gemini-3+, the thinking level. A `None` model falls back to `_DEFAULT_MODEL`. Per-run
overrides arrive via `PlanContext.*_model`.

Endpoint registry: `LLM_ENDPOINTS` names a JSON file that maps model names to servers that
speak the OpenAI chat-completions API (vLLM, llama.cpp, SGLang, hosted gateways), e.g.

    {"qwen3.8-flash-next": {"base_url": "http://127.0.0.1:30000/v1",
                            "key_file": "~/.config/llm/qwen.key"},
     "kimi-k3": {"base_url": "https://llm.example.org/v1", "model": "moonshotai/Kimi-K3.1-Pro",
                 "key_file": "~/.config/llm/endpoint.env", "key_var": "API_KEY",
                 "max_tokens": 32000, "structured_output": "json_schema"}}

Per entry: `base_url` (required); `model`, the id the server expects (default: the
registry name); the key from `api_key_env` (an environment variable), or `key_file` (a bare
key, or NAME=value lines with `key_var` naming the line), or "EMPTY"; optional
`max_tokens`, `timeout` (s), `max_retries` (the openai SDK's own resends on a timeout, 429,
5xx or connection error; SDK default 2), `temperature` (overrides the role's), and
`structured_output` ("json_schema", the default, or "function_calling") for servers that
reject JSON-schema response formats. Keys are read from files or the environment and
never logged.

Request fields for thinking models (each a dict of extra request fields, sent as the
request's `extra_body`; when two are combined, nested dicts such as `chat_template_kwargs`
are merged key by key, the later one winning):

- `no_thinking`: the fields that turn the model's thinking off, e.g.
  {"chat_template_kwargs": {"enable_thinking": false}}, or, for a model that cannot stop
  thinking, the smallest reasoning setting its server takes. Sent only by the retries: an
  empty plain answer is asked once more with them, an unusable structured answer is
  retried once with them (below), and the independent review's second attempt is made
  with them in place of the role's `thinking` fields (`attempt_model`).
- `thinking`: role -> fields merged into every request of that role, e.g.
  {"formatter": {"chat_template_kwargs": {"enable_thinking": false}}}. A role the
  registry does not name gets none, with two exceptions: `reviewer` (the independent
  review of a finished run) reads the `critic` fields when the registry does not name
  it, so a reasoning budget given to the critic bounds the review too; and `summariser`
  (the loop engineer's compaction summary, when it has a client of its own:
  `PlanContext.engineer_loop_summary_model`) reads the `coder` fields, the ones the
  summary is asked with when it runs on the loop's client. A role `chat_model` does not
  know is read under the same fallback key as its temperature ("formatter").
- `structured_body`: fields added to every `with_structured_output` call whatever the
  role, after the role's, e.g. a llama.cpp reasoning budget
  {"reasoning_budget_tokens": 4000, "reasoning_budget_message": "..."}.
- `reasoning_budget_field`: the dotted path of the request field that holds a reasoning
  budget on this server (e.g. "reasoning.max_tokens"), where the loop engineer's
  `engineer_loop_reasoning_budget` is put (`loop_engineer.reasoning_control`); default: a
  budget field the coder's fields already carry, else `reasoning_budget_tokens`.
- `max_tokens_retry`: `max_tokens` of the structured retry. Default: `max_tokens` when
  `no_thinking` is given (thinking off needs no larger limit), else 1.5x `max_tokens`.
- `extra_body`: fields sent with EVERY request of the endpoint, whatever the role, plain and
  structured calls and both retries alike, e.g. a gateway's cache switch
  {"cache": {"no-cache": true, "no-store": true}}. It is the lowest layer.

Precedence, lowest first (each layer deep-merged onto the one before, so a later layer
wins key by key inside nested dicts): `extra_body` < `thinking[role]` < `structured_body`
(structured calls) < `no_thinking` (the retries only). The review's second attempt is the
one request that drops a layer: it sends `extra_body` < `no_thinking`, without the role's
`thinking` fields, so that a reasoning budget and the switch that turns reasoning off are
never sent together in one nested field.

A structured answer is retried once, and only once, when it is unusable: it stopped at the
output limit (openai.LengthFinishReasonError) or did not parse or validate (a ValueError:
pydantic ValidationError, OutputParserException, JSONDecodeError, no parsed answer, or the
schema's own `structured_answer_problem` check, e.g. a failing verdict that gives no
reason). The schema check earns the retry only: a retry answer that fails it is logged and
returned, since a reason-less verdict is still a verdict and raising there ended runs whose
caller has no handler (the researcher's step evaluator). `answer_mode(out)` says which
attempt produced an answer ("first_attempt", "retry_no_thinking", "retry_max_tokens";
"model" for providers without the retry) and `answer_problem(out)` what the lenient check
let through. Entries are read when a (model, role) pair is first built, and the effective entry
is logged then (never the key): registry edits reach a running process only after a
restart.

The no-arg `proposer()/critic()/formatter()` wrappers honour the env overrides
`PROPOSE_MODEL / CRITIQUE_MODEL / FORMAT_MODEL` for the standalone examples.
"""

import json
import logging
import os
import re
import sys
import threading
import time
from functools import lru_cache

from langchain_google_genai import ChatGoogleGenerativeAI

# The google-genai SDK warns "Both GOOGLE_API_KEY and GEMINI_API_KEY are set..."
# on every client construction; we standardize on GOOGLE_API_KEY and pass it
# explicitly, so silence just that logger.
logging.getLogger("google_genai._api_client").setLevel(logging.ERROR)


_DEFAULT_MODEL = "gemini-3.1-flash-lite"

# temperature (+ Gemini thinking_level) per role.
_ROLE_DEFAULTS = {
    "generator": {"temperature": 1.0, "thinking_level": "low"},
    # Separate from `generator` so the engineer can stay low-temperature (correctness, not
    # creativity) and high-thinking while the planner/researcher stay creative.
    "coder":     {"temperature": 0.2, "thinking_level": "high"},
    "critic":    {"temperature": 0.4, "thinking_level": "low"},
    # The independent review of a finished run (`workflow/review.py`): the critic's settings under its own key, so a
    # registry can give the review a reasoning budget of its own (`_THINKING_FALLBACK` otherwise reads the critic's).
    "reviewer":  {"temperature": 0.4, "thinking_level": "low"},
    # The loop engineer's compaction summary on a client of its own (`loop_engineer.summary_client`): the coder's
    # settings, which are what the summary is asked with on the loop's client, under its own key, so a registry can
    # give the summary other request fields than the loop's turns (`_THINKING_FALLBACK` otherwise reads the coder's).
    "summariser": {"temperature": 0.2, "thinking_level": "high"},
    "formatter": {"temperature": 0.0},
    # A short judgement given as a structured answer (the intent gate): the formatter's temperature, but its own key
    # for the registry's `thinking` fields, so a formatter that does not think does not make the judge stop thinking.
    "classifier": {"temperature": 0.0},
}


# A role whose registry `thinking` fields are read under another role's key when the registry does not name it.
_THINKING_FALLBACK = {"reviewer": "critic", "summariser": "coder"}


def _google_api_key() -> str:
    key = os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError(
            "GOOGLE_API_KEY is not set. Copy .env.example to .env and fill it in."
        )
    return key


@lru_cache(maxsize=8)
def _registry(path: str, mtime: float) -> dict:
    with open(path) as fh:
        reg = json.load(fh)
    if not isinstance(reg, dict):
        raise ValueError("%s: the endpoint registry must be a JSON object of model -> endpoint" % path)
    for name, e in reg.items():
        if not isinstance(e, dict) or not e.get("base_url"):
            raise ValueError("%s: entry %r needs a base_url" % (path, name))
        for field in ("extra_body", "no_thinking", "structured_body", "thinking"):
            if e.get(field) is not None and not isinstance(e[field], dict):
                raise ValueError("%s: entry %r: %s must be a JSON object" % (path, name, field))
    return reg


def endpoints() -> dict:
    """The endpoint registry named by LLM_ENDPOINTS ({} when unset)."""
    path = os.environ.get("LLM_ENDPOINTS")
    if not path:
        return {}
    path = os.path.expanduser(path)
    return _registry(path, os.path.getmtime(path))


def endpoint_api_key(e: dict) -> str:
    """The API key of a registry entry: from `api_key_env`, `key_file` (+ `key_var`), else \"EMPTY\"."""
    if e.get("api_key_env"):
        key = os.environ.get(e["api_key_env"])
        if not key:
            raise RuntimeError("environment variable %s (api key for %s) is not set" % (e["api_key_env"], e["base_url"]))
        return key
    if e.get("key_file"):
        lines = [ln.strip() for ln in open(os.path.expanduser(e["key_file"])) if ln.strip() and not ln.startswith("#")]
        pairs = [ln.split("=", 1) for ln in lines if "=" in ln]
        if not pairs:
            return lines[0]
        if e.get("key_var"):
            for k, v in pairs:
                if k.strip() == e["key_var"]:
                    return v.strip().strip("'\"")
            raise RuntimeError("%s has no %s line" % (e["key_file"], e["key_var"]))
        if len(pairs) == 1:
            return pairs[0][1].strip().strip("'\"")
        raise RuntimeError("%s has several NAME=value lines: set key_var" % e["key_file"])
    return "EMPTY"


_BREVITY = ("Your previous answer to this request could not be used: it ran out of output tokens or did not match "
            "the required format. Keep any reasoning short and give the structured answer directly, with every "
            "field filled in.")


_EMPTY_NOTE = ("Your previous answer to this request was empty: the output-token budget ran out before the answer "
               "began. Keep any reasoning short and write the answer directly.")


def _add_brevity(inp, note=_BREVITY):
    """Append a note (by default the brevity request) to a chat input (a string, a list of messages, or a prompt
    value)."""
    from langchain_core.messages import HumanMessage
    if isinstance(inp, str):
        return inp + "\n\n" + note
    msgs = inp.to_messages() if hasattr(inp, "to_messages") else list(inp)
    return msgs + [HumanMessage(note)]


def _msg_text(msg) -> str:
    t = getattr(msg, "text", "")
    if isinstance(t, str):                 # langchain-core 1.x: a str property (also callable, deprecated)
        return str(t)
    t = t() if callable(t) else t          # older versions: a method
    return t if isinstance(t, str) else str(getattr(msg, "content", "") or "")


def _structured_error_types():
    """Errors that earn a structured call its one retry: an overflow (LengthFinishReasonError, a thinking model spent
    its budget reasoning) or an answer that does not parse or validate (pydantic ValidationError,
    OutputParserException, JSONDecodeError, LangChain's "no 'parsed' field", `structured_answer_problem`: all
    ValueError). An HTTP error from the server (openai.APIStatusError) is not one of them."""
    try:
        from openai import LengthFinishReasonError
        return (LengthFinishReasonError, ValueError)
    except ImportError:  # pragma: no cover - openai always ships with langchain_openai
        return (ValueError,)


_length_error_types = _structured_error_types   # earlier name


def _short(err, n=300) -> str:
    return ("%s: %s" % (type(err).__name__, " ".join(str(err).split())))[:n]


def transient_model_errors():
    """Errors of a model call worth one more try after a pause: the request timed out (openai / anthropic
    APITimeoutError, an httpx read timeout from the Gemini client) or the server answered with a 5xx (openai /
    anthropic InternalServerError; anthropic's 529 OverloadedError and the Vertex / Bedrock clients' 503
    ServiceUnavailableError and 504 DeadlineExceededError, which are not InternalServerError subclasses;
    google-genai ServerError). Authentication, unknown model, bad request, rate-limit (429) and quota errors, and a
    server that cannot be reached, are not: those are a wrong configuration or a server that is gone, and they
    raise at once."""
    types: list = []
    for mod, names in (("openai", ("APITimeoutError", "InternalServerError")),
                       ("anthropic", ("APITimeoutError", "InternalServerError")),
                       ("anthropic._exceptions", ("OverloadedError", "ServiceUnavailableError",
                                                  "DeadlineExceededError")),
                       ("google.genai.errors", ("ServerError",)),
                       ("httpx", ("ReadTimeout",))):
        try:
            m = __import__(mod, fromlist=list(names))
        except ImportError:  # pragma: no cover - optional provider
            continue
        types += [getattr(m, n) for n in names if isinstance(getattr(m, n, None), type)]
    return tuple(types)


def model_failure_types():
    """Errors of a model call that a graph node may absorb (fall back, judge again) rather than end the run on: an
    unusable answer (`_structured_error_types`), a request that timed out, or a 5xx from the server
    (`transient_model_errors`). Authentication, not-found, rate-limit and connection errors are not in it: those are
    a wrong configuration or a server that is gone, and carrying on would score every later step as the model's
    failure."""
    return tuple(_structured_error_types()) + transient_model_errors()


# Seconds between a model call that timed out or got a 5xx and its one retry (`invoke_with_transient_retry`).
TRANSIENT_RETRY_PAUSE_S = 30.0

# A call that ran this long before failing gets no retry of its own: the provider's client already resent it on
# its timeouts and 5xx (openai and anthropic up to 3 tries of 600 s by default, google-genai up to 6), so a second
# round would only double the time it takes to find a server that is not answering.
TRANSIENT_RETRY_MAX_ELAPSED_S = 900.0

# Request timeout of the Gemini client, in seconds. google-genai sets none, so a server that stops answering
# would hang the call for ever; 600 s is the openai and anthropic SDKs' default.
GEMINI_TIMEOUT_S = 600.0


def failure_phrase(err: BaseException) -> str:
    """How a call that raised `err` out of `invoke_with_transient_retry` failed: "failed twice, after one retry",
    or, when the first call ran past the cap, "failed after N s, with no retry (its client had already resent it)"."""
    elapsed = getattr(err, "model_call_unretried_after_s", None)
    if elapsed is None:
        return "failed twice, after one retry"
    return "failed after %.0f s, with no retry (its client had already resent it)" % elapsed


class ModelCallFailed(RuntimeError):
    """A model call of `role` that timed out or got a 5xx, after its retry (`invoke_with_transient_retry`). Raised where the
    failure ends the run (planner, plan reviewer, researcher), with a message that says which call failed and why;
    `record()` is the same as a dict for a status file or a step outcome. The original error is `__cause__`."""

    def __init__(self, role: str, err: BaseException):
        self.role = role
        self.error = _short(err)
        super().__init__("the %s model call %s (%s); the run ends here" % (role, failure_phrase(err), self.error))

    def record(self) -> dict:
        return {"role": self.role, "error": self.error, "reason": str(self)}


def invoke_with_transient_retry(call, label: str, pause_s: float | None = None,
                                max_elapsed_s: float | None = None):
    """`call()`, tried once more after `pause_s` seconds (default `TRANSIENT_RETRY_PAUSE_S`) when it raised one of
    `transient_model_errors`, unless that first call ran longer than `max_elapsed_s` (default
    `TRANSIENT_RETRY_MAX_ELAPSED_S`) before failing: its error then raises at once. The retry's error raises as it
    is (the first one is logged, not chained); any other error raises at once. Every failure is logged under
    `label`."""
    import time
    pause = TRANSIENT_RETRY_PAUSE_S if pause_s is None else pause_s
    cap = TRANSIENT_RETRY_MAX_ELAPSED_S if max_elapsed_s is None else max_elapsed_s
    t0 = time.monotonic()
    try:
        return call()
    except transient_model_errors() as err:
        elapsed = time.monotonic() - t0
        if elapsed > cap:
            try:
                err.model_call_unretried_after_s = elapsed     # read by `failure_phrase`
            except AttributeError:  # pragma: no cover - an exception without a __dict__
                pass
            print("[llms] %s: model call failed after %.0fs (%s); no retry, its client already resent it"
                  % (label, elapsed, _short(err)), file=sys.stderr, flush=True)
            raise
        print("[llms] %s: model call failed (%s); retrying once in %gs" % (label, _short(err), pause),
              file=sys.stderr, flush=True)
    time.sleep(pause)
    try:
        return call()
    except transient_model_errors() as err:
        print("[llms] %s: the retry failed too (%s)" % (label, _short(err)), file=sys.stderr, flush=True)
        raise


def invoke_or_end(role: str, call, label: str):
    """`call()` with one retry after a pause on a timeout or a 5xx (`invoke_with_transient_retry`), for a call whose
    failure ends the run (planner, plan reviewer, researcher): a second such failure raises `ModelCallFailed`, whose
    message says which call failed and why. Any other error raises unchanged."""
    try:
        return invoke_with_transient_retry(call, label=label)
    except transient_model_errors() as err:
        failed = ModelCallFailed(role, err)
        print("[%s] %s" % (role, failed), file=sys.stderr, flush=True)
        raise failed from err


def _tag(out, mode=None, problem=None):
    """Mark a structured answer with the attempt that produced it (and what the lenient check let through). Stored
    outside the model's fields, so equality, dumps and checkpoints are unchanged; an answer that cannot carry an
    attribute (a dict) is left alone."""
    for name, value in (("_answer_mode", mode), ("_answer_problem", problem)):
        if value is not None:
            try:
                object.__setattr__(out, name, value)
            except (AttributeError, TypeError):
                pass
    return out


def answer_mode(out) -> str:
    """Which attempt produced a structured answer: "first_attempt", "retry_no_thinking", "retry_max_tokens", or
    "model" (a provider without the structured retry, or an answer built in code)."""
    return getattr(out, "_answer_mode", None) or "model"


def answer_problem(out):
    """What `structured_answer_problem` found in an answer the lenient retry check returned anyway, else None."""
    return getattr(out, "_answer_problem", None)


def _with_length_retry(first, second, label="structured call", note="", retry_mode="retry"):
    """`first`, falling back once to `second` when `first` raises one of `_structured_error_types`. Both failures are
    logged; when the retry fails too, its own error is raised (the first one is its __context__). The answer is
    tagged with the attempt that produced it (`answer_mode`)."""
    from langchain_core.runnables import RunnableLambda
    types = _structured_error_types()

    def _run(inp, config=None):
        try:
            return _tag(first.invoke(inp, config), "first_attempt")
        except types as err:
            print("[llms] %s: structured answer unusable (%s); retrying once%s" % (label, _short(err), note),
                  file=sys.stderr, flush=True)
        try:
            return _tag(second.invoke(inp, config), retry_mode)
        except Exception as err2:
            print("[llms] %s: the structured retry failed too (%s)" % (label, _short(err2)), file=sys.stderr, flush=True)
            raise

    wrapper = RunnableLambda(_run, name="structured_retry")
    wrapper.first_attempt, wrapper.retry = first, second    # for introspection (tests)
    return wrapper


_with_structured_retry = _with_length_retry


def _merge_body(*bodies) -> dict | None:
    """Combine extra_body dicts, later ones winning; nested dicts (`chat_template_kwargs`) are merged key by key
    rather than replaced whole."""
    out: dict = {}
    for b in bodies:
        for k, v in (b or {}).items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = _merge_body(out[k], v)
            else:
                out[k] = dict(v) if isinstance(v, dict) else v
    return out or None


def _is_structured_call(kwargs) -> bool:
    """Was this request bound by `with_structured_output`? json_schema / json_mode bind `response_format`, and every
    method binds `ls_structured_output_format` (function_calling binds the schema as a forced tool). A bare
    `bind_tools` (the ReAct researcher) is not structured: its turns keep the empty-answer retry."""
    return "response_format" in kwargs or "ls_structured_output_format" in kwargs


def _has_tool_calls(msg) -> bool:
    return bool(getattr(msg, "tool_calls", None) or getattr(msg, "invalid_tool_calls", None))


def _check_answer(out, schema, strict=True, label="structured call"):
    """Raise ValueError for a structured answer that parsed but cannot be used: none at all (function_calling with no
    tool call), or, when `strict` (the first attempt), one the schema's `structured_answer_problem` rejects. On the
    retry (`strict` False) such an answer is logged, tagged (`answer_problem`) and returned: the check is worth one
    retry, not a crash. Applied on OpenAI-compatible endpoints only, so other providers' answers are read exactly as
    before."""
    if isinstance(schema, type) and out is None:
        raise ValueError("the model gave no structured answer")
    problem = getattr(out, "structured_answer_problem", None)
    if callable(problem):
        reason = problem()
        if reason and strict:
            raise ValueError("%s answer rejected: %s" % (type(out).__name__, reason))
        if reason:
            print("[llms] %s: answer used as it is, no retry left (%s)" % (label, reason), file=sys.stderr, flush=True)
            _tag(out, problem=reason)
    return out


_LOGGED_ENTRIES: set = set()


def _log_entry(name: str, e: dict, role, role_body, max_tokens) -> None:
    """Once per (model, role): the registry fields this client was built with (never the key), so a run's log says
    which configuration produced its answers. `role_body` is the role's `thinking` fields; `extra_body` is the
    endpoint-wide layer under them."""
    if (name, role) in _LOGGED_ENTRIES:
        return
    _LOGGED_ENTRIES.add((name, role))
    print("[llms] %s (role %s): model=%s max_tokens=%s max_tokens_retry=%s structured_output=%s extra_body=%s "
          "no_thinking=%s thinking[%s]=%s structured_body=%s" % (
              name, role, e.get("model") or name, max_tokens, e.get("max_tokens_retry"),
              e.get("structured_output", "json_schema"), json.dumps(e.get("extra_body")),
              json.dumps(e.get("no_thinking")), role, json.dumps(role_body),
              json.dumps(e.get("structured_body"))), file=sys.stderr, flush=True)


def _role_thinking(e: dict, role: str | None):
    """The entry's `thinking` fields of a role: its own, else those of the role it falls back to
    (`_THINKING_FALLBACK`), else None."""
    fields = e.get("thinking") or {}
    if role in fields:
        return fields[role]
    return fields.get(_THINKING_FALLBACK.get(role))


# The run-metadata key under which a registry client names its entry. A callback that records calls per model (a
# cost record, a trace) otherwise sees only the id the request carries (the entry's `model`), which several
# entries of one served model share: the calls of an entry with other request fields or another price could not be
# told from the calls of the first entry of that id.
ENDPOINT_METADATA_KEY = "llm_endpoint"


# A reply with status 200 whose body is not JSON (a gateway returned 22 bytes and no usage, and the loop's call
# raised JSONDecodeError, which ended its attempt) is sent once more after this pause; a second such reply raises.
NON_JSON_RETRY_PAUSE_S = 5.0


def body_not_json(err: BaseException) -> bool:
    """`err` is the SDK failing to decode a response body as JSON (a 200 whose body is not JSON), not a JSON error of
    the engine's own code: a JSONDecodeError raised inside the openai package."""
    if not isinstance(err, json.JSONDecodeError):
        return False
    tb = err.__traceback__
    while tb is not None:
        if f"{os.sep}openai{os.sep}" in tb.tb_frame.f_code.co_filename:
            return True
        tb = tb.tb_next
    return False


def _compat_model(name: str, e: dict, temperature, role: str | None = None):
    from langchain_openai import ChatOpenAI
    from langchain_core.runnables import RunnableLambda

    method = e.get("structured_output", "json_schema")

    class _CompatChatOpenAI(ChatOpenAI):
        """ChatOpenAI pointed at an OpenAI-compatible server, with the server's structured-output method.

        A structured call sends the entry's `structured_body` (e.g. a reasoning budget) on top of the role's fields. An
        unusable structured answer (see `_structured_error_types`: an overflow, or an answer that does not parse or
        validate) is retried once, with the endpoint's `no_thinking` fields and the same `max_tokens` when the registry
        gives them (else 1.5x `max_tokens`, or `max_tokens_retry`, with `structured_body` kept), and a note asking for
        brief reasoning; a second failure raises, except that the schema's own check only logs on the retry. Without
        this, one overlong evaluator or formatter answer ended the whole run: DeepSeek and Qwen
        step evaluators overflowed 32k and 48k tokens and ended 9 of 12 overnight benchmark runs (22-23 Nov 2026)."""

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            """One request; a reply whose body is not JSON (`body_not_json`) is sent once more after
            `NON_JSON_RETRY_PAUSE_S`, and logged. Every call of this client goes through here: the loop's (tools
            bound), the plain and structured calls, the review's attempts."""
            try:
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
            except json.JSONDecodeError as err:
                if not body_not_json(err):
                    raise
                print("[llms] %s replied with a body that is not JSON (%s); sending the request once more in %g s"
                      % (self.model_name, str(err)[:120], NON_JSON_RETRY_PAUSE_S), file=sys.stderr, flush=True)
                time.sleep(NON_JSON_RETRY_PAUSE_S)
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        def invoke(self, input, config=None, **kwargs):
            """A plain answer with no text (a thinking model spent its whole budget reasoning: finish_reason
            "length", content empty) is asked once more, with the endpoint's `no_thinking` request fields when the
            registry gives them and a note asking for a direct answer. The engineer's six attempts were otherwise
            all lost to the same overlong thinking, at up to five minutes each. A reply that holds tool calls is not
            empty, and a structured call is left to the structured retry (one retry path, not two nested)."""
            return self.invoke_recorded(input, None, config=config, **kwargs)

        def invoke_recorded(self, input, calls=None, config=None, **kwargs):
            """`invoke`, with every reply received appended to the list `calls` as it arrives, as {"reply",
            "seconds", "retry"}: the empty reply that the retry replaces first, then the retry's. `invoke` returns
            only the second, so the tokens and the time of the first are otherwise seen by no caller; a caller
            that counts them reads them here (`invoke_recorded`), the first one even when the retry raises."""
            t0 = time.monotonic()
            try:
                msg = super().invoke(input, config=config, **kwargs)
            except Exception as err:
                breaker_report(name, err)
                raise
            breaker_report(name)
            if calls is not None:
                calls.append({"reply": msg, "seconds": time.monotonic() - t0, "retry": False})
            if _msg_text(msg).strip() or _has_tool_calls(msg) or _is_structured_call(kwargs):
                return msg
            reason = (getattr(msg, "response_metadata", None) or {}).get("finish_reason")
            extra = e.get("no_thinking")
            print("[llms] %s returned an empty answer (finish_reason=%s); asking once more%s" % (
                self.model_name, reason, " with thinking off" if extra else ""), file=sys.stderr, flush=True)
            retry = self.model_copy(update={"extra_body": _merge_body(self.extra_body, extra)}) if extra else self
            t1 = time.monotonic()
            out = ChatOpenAI.invoke(retry, _add_brevity(input, _EMPTY_NOTE), config=config, **kwargs)
            if calls is not None:
                calls.append({"reply": out, "seconds": time.monotonic() - t1, "retry": True})
            return out

        def invoke_once(self, input, config=None, **kwargs):
            """One request, without the empty-answer retry above: for a caller that makes and records its own
            attempts (`invoke_once`). Its outcome reaches the endpoint's breaker (`breaker_report`)."""
            try:
                msg = ChatOpenAI.invoke(self, input, config=config, **kwargs)
            except Exception as err:
                breaker_report(name, err)
                raise
            breaker_report(name)
            return msg

        def with_structured_output(self, schema=None, *, method=None, **kwargs):
            base = self
            if e.get("structured_body"):
                base = self.model_copy(update={"extra_body": _merge_body(self.extra_body, e["structured_body"])})
            label = "%s %s" % (self.model_name, getattr(schema, "__name__", "structured call"))
            strict = RunnableLambda(lambda out: _check_answer(out, schema, True, label), name="check_structured_answer")
            lenient = RunnableLambda(lambda out: _check_answer(out, schema, False, label),
                                     name="check_structured_retry_answer")
            first = ChatOpenAI.with_structured_output(base, schema, method=method or _method, **kwargs)
            no_thinking = e.get("no_thinking")
            if not (self.max_tokens or no_thinking):   # no retry: the only answer is checked leniently
                return first | lenient | RunnableLambda(lambda out: _tag(out, "first_attempt"), name="tag_answer")
            if no_thinking:   # thinking off: the same limit is ample
                limit = e.get("max_tokens_retry") or self.max_tokens
                update = {"extra_body": _merge_body(base.extra_body, no_thinking),
                          "max_tokens": int(limit) if limit else None}
                mode = "retry_no_thinking"
            else:             # built from `base`, so the retry keeps structured_body
                update = {"max_tokens": int(e.get("max_tokens_retry") or int(1.5 * self.max_tokens))}
                mode = "retry_max_tokens"
            retry_model = base.model_copy(update=update)
            second = RunnableLambda(_add_brevity) | ChatOpenAI.with_structured_output(
                retry_model, schema, method=method or _method, **kwargs) | lenient
            note = (" with thinking off (max_tokens=%s)" % update["max_tokens"] if no_thinking
                    else " with max_tokens=%s" % update["max_tokens"])
            return _with_length_retry(first | strict, second, label=label, note=note, retry_mode=mode)

    _method = method
    # The entry's name travels with every call of the client as run metadata (`ENDPOINT_METADATA_KEY`): it is given
    # to the callbacks of the run and is no part of the request.
    kw = {"model": e.get("model") or name, "base_url": e["base_url"], "api_key": endpoint_api_key(e),
          "stream_usage": True, "metadata": {ENDPOINT_METADATA_KEY: name}}
    t = e.get("temperature", temperature)
    if t is not None:
        kw["temperature"] = t
    if e.get("max_tokens"):
        kw["max_tokens"] = int(e["max_tokens"])
    if e.get("timeout"):
        kw["timeout"] = float(e["timeout"])
    if e.get("max_retries") is not None:
        kw["max_retries"] = int(e["max_retries"])
    role_body = _merge_body(_role_thinking(e, role)) if role else None
    # `extra_body` is the endpoint-wide base layer: everything later (structured_body, no_thinking) is merged onto
    # `self.extra_body`, so it reaches every request and both retries.
    body = _merge_body(e.get("extra_body"), role_body)
    if body:
        kw["extra_body"] = body
    _log_entry(name, e, role, role_body, kw.get("max_tokens"))
    return _CompatChatOpenAI(**kw)


# Input context windows (tokens) of the model families a model name outside the endpoint registry reaches directly
# (`_provider`: Google, OpenAI, Anthropic), from the providers' model documentation: ai.google.dev/gemini-api/docs/models
# (every Gemini model from 1.5 on takes 1,048,576 input tokens, 1.5 Pro 2,097,152), platform.openai.com/docs/models
# (GPT-4.1 1,047,576; GPT-5 400,000 of context of which at most 272,000 input, the number used here; GPT-4o and
# GPT-4 Turbo 128,000; o1, o3 and o4-mini 200,000), docs.anthropic.com/en/docs/about-claude/models (200,000 for
# every Claude model; 1M only behind a beta header the client does not send). First match wins; a name that matches
# none takes `engineer_loop_context_tokens`. A Gemini loop called directly used to get the 65,536-token fallback
# and compacted 627 times in one run with a 1M-token window.
KNOWN_CONTEXT_WINDOWS = (
    (r"gemini-1\.5-pro", 2_097_152),
    (r"gemini-(1\.5|[2-9])", 1_048_576),
    (r"gpt-4\.1", 1_047_576),
    (r"gpt-5", 272_000),
    (r"gpt-4o|gpt-4-turbo|chatgpt-4o", 128_000),
    (r"o1-mini", 128_000),
    (r"o1|o3|o4", 200_000),
    (r"claude-", 200_000),
)


def known_context_window(model: str | None) -> int | None:
    """The input context window of a model called directly (not through the endpoint registry), from
    `KNOWN_CONTEXT_WINDOWS` by family name; None for a registry model or a name of no known family."""
    if not model or model in endpoints():
        return None
    name = model.lower().split("/")[-1]
    for pattern, tokens in KNOWN_CONTEXT_WINDOWS:
        if re.match(pattern, name):
            return tokens
    return None


def _named_provider(model: str) -> str | None:
    """The provider a model name outside the endpoint registry says it is served by, or None when the name says
    none (`_provider` then sends it to the default one)."""
    m = model.lower()
    if m.startswith(("gpt-", "gpt4", "o1", "o3", "o4", "chatgpt")):
        return "openai"
    if m.startswith("claude"):
        return "anthropic"
    if m.startswith(("gemini", "models/gemini")):
        return "google"
    return None


def _provider(model: str) -> str:
    """The provider of a model: "compat" if the endpoint registry lists it, else inferred from the name."""
    if model in endpoints():
        return "compat"
    return _named_provider(model) or "google"  # gemini-* and the default


def _is_openai_reasoning(model: str) -> bool:
    """o-series reasoning models (o1/o3/o4) reject the `temperature` arg."""
    return model.lower().startswith(("o1", "o3", "o4"))


def _gemini_supports_thinking_level(model: str) -> bool:
    """`thinking_level` is a Gemini-3+ knob; 2.x rejects it. Read from the major version, so gemini-4-* and later
    keep it (a name prefix check silently dropped it for Gemini 4)."""
    m = re.match(r"gemini-(\d+)", model.lower())
    return bool(m) and int(m.group(1)) >= 3


def _role_key(role: str) -> str:
    """The `_ROLE_DEFAULTS` key a role is read under; an unknown role falls back to the formatter's (temperature and
    the registry's `thinking` fields alike)."""
    return role if role in _ROLE_DEFAULTS else "formatter"


@lru_cache(maxsize=None)
def chat_model(model: str | None = None, role: str = "generator", thinking_level: str | None = None):
    """Build a chat model for `role`, honoring a per-run `model` override.

    Cached by `(model, role, thinking_level)` so repeated calls reuse the client. An unknown
    role falls back to the `formatter` settings. `thinking_level` replaces the role's Gemini
    thinking level for this one client (Gemini 3+ only; other providers ignore it), e.g. the
    image reviewer's "high" on the critic role, leaving every other critic call at "low".
    """
    model = model or _DEFAULT_MODEL
    role_key = _role_key(role)
    cfg = _ROLE_DEFAULTS[role_key]
    temperature = cfg.get("temperature")
    thinking_level = thinking_level or cfg.get("thinking_level")
    provider = _provider(model)

    if provider == "compat":
        return _compat_model(model, endpoints()[model], temperature, role_key)

    if provider == "openai":
        from langchain_openai import ChatOpenAI
        kw = {"model": model}
        if temperature is not None and not _is_openai_reasoning(model):
            kw["temperature"] = temperature
        return ChatOpenAI(**kw)

    if provider == "anthropic":
        from langchain_anthropic import ChatAnthropic
        kw = {"model": model}
        if temperature is not None:
            kw["temperature"] = temperature
        return ChatAnthropic(**kw)

    # google (gemini-* and the default)
    kw = {"model": model, "google_api_key": _google_api_key(), "timeout": GEMINI_TIMEOUT_S}
    if temperature is not None:
        kw["temperature"] = temperature
    if thinking_level is not None and _gemini_supports_thinking_level(model):
        kw["thinking_level"] = thinking_level
    return ChatGoogleGenerativeAI(**kw)


# ── one bounded attempt of a call that has its own attempts ──────────────


def no_thinking_fields(model: str | None) -> dict | None:
    """The registry's `no_thinking` fields of a model; None for a model without them or outside the registry."""
    model = model or _DEFAULT_MODEL
    return (endpoints().get(model) or {}).get("no_thinking") or None


def attempt_model(model: str | None, role: str, timeout_s: float | None = None, no_thinking: bool = False):
    """(client, thinking_off): a client of `model` for ONE attempt of a call whose caller makes, times and records
    its own attempts (the independent review). For a registry model: with `timeout_s`, the request times out after
    at most that long (the entry's own `timeout` when shorter) and the client does not resend it (`max_retries` 0),
    so the attempt's time is the caller's to bound and every resend is the caller's to make and record
    (`resend_reason`, `retry_after_s`); with `no_thinking`, the entry's `no_thinking` fields are sent in
    place of the role's `thinking` fields (on top of the endpoint-wide `extra_body`), and `thinking_off` says
    whether the entry had any (without them the role's fields stay). Such a client is built for the attempt and not
    cached. Any other model, or a registry model with neither, is `chat_model(model, role)`: its provider's client
    keeps its own timeout and has no thinking switch here."""
    model = model or _DEFAULT_MODEL
    if _provider(model) != "compat" or not (timeout_s or no_thinking):
        return chat_model(model, role), False
    e = dict(endpoints()[model])
    if timeout_s:
        e["timeout"] = min(float(e.get("timeout") or timeout_s), float(timeout_s))
        e["max_retries"] = 0
    role_key = _role_key(role)
    off = bool(no_thinking and e.get("no_thinking"))
    if off:     # the role's thinking fields are left out: a budget and the off switch may share one nested field
        e["thinking"] = {role_key: e["no_thinking"]}
    return _compat_model(model, e, _ROLE_DEFAULTS[role_key].get("temperature"), role_key), off


def invoke_once(client, input, config=None):
    """One request to `client`: a registry model's `invoke_once` (no empty-answer retry inside), else `invoke`."""
    once = getattr(client, "invoke_once", None)
    return once(input, config=config) if callable(once) else client.invoke(input, config=config)


def invoke_recorded(client, input, calls: list, config=None):
    """`client.invoke(input, config)`, with every reply received appended to `calls` as it arrives, as {"reply": the
    message, "seconds": the time of its request, "retry": whether it is the empty-answer retry}. A registry model
    whose first answer is empty makes two requests and returns the second (its `invoke`): both are in `calls`, the
    first one even when the retry raises, so a caller that counts tokens and time counts both. Any other client
    makes one request."""
    recorded = getattr(client, "invoke_recorded", None)
    if callable(recorded):
        return recorded(input, calls, config=config)
    t0 = time.monotonic()
    msg = client.invoke(input, config=config)
    calls.append({"reply": msg, "seconds": time.monotonic() - t0, "retry": False})
    return msg


def model_name_problem(model: str | None) -> str | None:
    """Why `model` cannot be given a client of its own, or None: a name is usable when the endpoint registry lists
    it, or when a provider serves it by its name (`_named_provider`). Any other name, an entry's name one letter
    off included, would be sent to the default provider, and fail at its first call."""
    if not isinstance(model, str) or not model.strip():
        return "is not a model name"
    registry = endpoints()
    if model in registry or _named_provider(model) is not None:
        return None
    if not os.environ.get("LLM_ENDPOINTS"):
        listed = "there is no endpoint registry (LLM_ENDPOINTS is not set)"
    else:
        import difflib

        close = difflib.get_close_matches(model, list(registry), n=3, cutoff=0.6)
        listed = ("the endpoint registry (LLM_ENDPOINTS) has %d entries and none of that name" % len(registry)
                  + ("; closest: %s" % ", ".join(close) if close else ""))
    return "is neither an entry of the endpoint registry nor a model a provider serves by that name: %s" % listed


def resend_reason(err: BaseException) -> str | None:
    """Why the request that raised `err` may be sent again by a caller that makes its own resends: "rate_limit"
    (a 429), "timeout" or "server_error" (`transient_model_errors`, or any other 5xx), or "connection" (the server
    was not reached or the connection broke: the openai / anthropic APIConnectionError, an httpx transport error,
    a ConnectionError). None for every other error: authentication, unknown model, bad request, a 429 that reports
    an exhausted quota, and a plain TimeoutError (raised by a caller's own bound, not by a request)."""
    status = getattr(err, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(err, "response", None), "status_code", None)
    if not isinstance(status, int):
        status = getattr(err, "code", None)                 # google-genai: the HTTP status as `code`
    status = status if isinstance(status, int) and not isinstance(status, bool) else None
    if status == 429:
        return None if getattr(err, "code", None) == "insufficient_quota" else "rate_limit"
    if isinstance(err, transient_model_errors()):
        return "timeout" if "timeout" in type(err).__name__.lower() else "server_error"
    if status is not None and 500 <= status <= 599:
        return "server_error"
    types: list = [ConnectionError]
    for mod, name in (("openai", "APIConnectionError"), ("anthropic", "APIConnectionError"),
                      ("httpx", "TransportError")):
        try:
            t = getattr(__import__(mod, fromlist=[name]), name, None)
        except ImportError:  # pragma: no cover - optional provider
            continue
        if isinstance(t, type):
            types.append(t)
    if isinstance(err, tuple(types)):
        return "timeout" if "timeout" in type(err).__name__.lower() else "connection"
    return None


# ── circuit breaker per endpoint ─────────────────────────────────────────
#
# A gateway that is not serving refused every review's configured model with "Connection error.", sent again twice
# after 30 s pauses before the fallback answered: about 70 s lost per review call, 36 times in three benchmark jobs.
# The breaker remembers, for the whole process, that an endpoint is not reachable, so that a caller with a fallback
# goes to it at once; the endpoint stays the primary and is tried again after a cool-down.

BREAKER_COOLDOWN_S = 300.0
_BREAKERS: dict = {}
_BREAKER_LOCK = threading.Lock()


def endpoint_key(model: str | None) -> str:
    """The endpoint a model is served by: its registry entry's `base_url` (trailing slash dropped), else its
    provider (`provider:openai`, `provider:anthropic`, `provider:google`)."""
    model = model or _DEFAULT_MODEL
    try:
        e = endpoints().get(model)
    except Exception:  # noqa: BLE001 - a broken registry: the model is keyed by its name
        e = None
    if e and e.get("base_url"):
        return str(e["base_url"]).rstrip("/")
    return f"provider:{_provider(model)}"


def connection_failure(err: BaseException) -> str | None:
    """A short description when `err` says the endpoint was not reached: connection refused or reset, a name that
    does not resolve, a TLS failure, a connect timeout, the SDKs' connection errors; None for anything else, among
    them an HTTP error with a status (4xx, 5xx: the endpoint answered) and a read timeout (the endpoint was reached
    and a long generation ran out of time)."""
    import socket
    import ssl

    try:
        import httpx
        connect_types = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, httpx.UnsupportedProtocol)
        read_types = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, httpx.ReadError)
    except ImportError:  # pragma: no cover
        connect_types, read_types = (), ()
    chain, seen = [], set()
    e = err
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        chain.append(e)
        e = e.__cause__ or e.__context__
    for x in chain:
        status = getattr(x, "status_code", None)
        if isinstance(status, int) and not isinstance(status, bool):
            return None                                   # the endpoint answered with a status
        if read_types and isinstance(x, read_types):
            return None
        if connect_types and isinstance(x, connect_types):
            return f"{type(x).__name__}: {str(x)[:200]}"
        if isinstance(x, (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, socket.gaierror,
                          ssl.SSLError)):
            return f"{type(x).__name__}: {str(x)[:200]}"
    for x in chain:
        name = type(x).__name__
        if name == "APIConnectionError" and type(x).__module__.split(".")[0] in ("openai", "anthropic"):
            return f"{name}: {str(x)[:200]}"              # no transport error under it: the SDK's own verdict
    return None


def breaker_admit(model: str | None, cooldown_s: float | None = None) -> tuple:
    """("closed" | "probe" | "open", info) for a call to `model` by a caller that has a fallback. "closed": call it.
    "open": its endpoint failed to connect less than `cooldown_s` ago (`BREAKER_COOLDOWN_S` when None): go to the
    fallback. "probe": the cool-down is over and this caller (one at a time) calls the endpoint to decide; every other
    caller meanwhile gets "open". `info`: {"endpoint", "open_s" (seconds since it opened), "error", "opened"}."""
    key = endpoint_key(model)
    cool = BREAKER_COOLDOWN_S if cooldown_s is None else float(cooldown_s)
    now = time.time()
    with _BREAKER_LOCK:
        b = _BREAKERS.get(key)
        if not b or b.get("open_since") is None:
            return "closed", {"endpoint": key}
        info = {"endpoint": key, "open_s": round(now - b["open_since"], 1), "error": b.get("error"),
                "opened": b.get("opened", 1)}
        # A probe that never reported (its caller gave up on it) is lost after another cool-down.
        probing = b.get("probing") and now - b.get("probe_since", now) < cool
        if now - b["open_since"] < cool or probing:
            return "open", info
        b.update(probing=True, probe_since=now)
        return "probe", info


def breaker_report(model: str | None, err: BaseException | None = None) -> str | None:
    """Tell the endpoint's breaker how a call to `model` ended: `err` None (an answer) or any error that is not a
    connection failure (the endpoint was reached) closes it; a connection failure (`connection_failure`) opens it, or
    opens it again after a failed probe. Returns the connection failure's description, else None. Thread-safe."""
    key = endpoint_key(model)
    why = connection_failure(err) if err is not None else None
    with _BREAKER_LOCK:
        b = _BREAKERS.setdefault(key, {"open_since": None, "opened": 0})
        if why:
            if b.get("open_since") is None or b.get("probing"):
                b["opened"] = b.get("opened", 0) + 1
            b.update(open_since=time.time(), error=why, probing=False)
        else:
            b.update(open_since=None, probing=False)
    if why:
        print(f"[llms] {key} not reached ({why}); callers with a fallback use it for the next "
              f"{BREAKER_COOLDOWN_S:g} s or the run's setting", file=sys.stderr, flush=True)
    return why


def breaker_state(model: str | None = None) -> dict:
    """{endpoint: {"open", "open_s", "error", "opened"}} of every breaker (or of `model`'s endpoint), for records."""
    now = time.time()
    with _BREAKER_LOCK:
        items = _BREAKERS.items() if model is None else [(endpoint_key(model), _BREAKERS.get(endpoint_key(model)))]
        return {k: {"open": b.get("open_since") is not None,
                    "open_s": round(now - b["open_since"], 1) if b.get("open_since") is not None else None,
                    "error": b.get("error"), "opened": b.get("opened", 0)} for k, b in items if b}


def breaker_reset() -> None:
    """Forget every breaker (tests)."""
    with _BREAKER_LOCK:
        _BREAKERS.clear()


def client_resends(client) -> bool:
    """Whether `client` sends a failed request again by itself: its `max_retries` is above 0, or None (the default
    of its provider's SDK). A client built by `attempt_model` with a time bound has 0, and a client without the
    field does not resend."""
    if not hasattr(client, "max_retries"):
        return False
    n = client.max_retries
    return n is None or (isinstance(n, int) and not isinstance(n, bool) and n > 0)


def retry_after_s(err: BaseException) -> float | None:
    """The seconds the server asked to wait before the next request, from the response headers of `err`
    (`retry-after-ms`, or `retry-after` as seconds or as an HTTP date); None when the error has no such header or
    its value cannot be read."""
    headers = getattr(getattr(err, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        ms, after = headers.get("retry-after-ms"), headers.get("retry-after")
    except Exception:  # noqa: BLE001 - headers of an unknown client
        return None
    seconds = None
    try:
        if ms is not None:
            seconds = float(ms) / 1000.0
        elif after is not None:
            seconds = float(after)
    except (TypeError, ValueError):
        try:
            import time
            from email.utils import parsedate_to_datetime

            seconds = parsedate_to_datetime(str(after)).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    if seconds is None or seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return max(0.0, seconds)


# Where each provider's message metadata says why a reply ended: `finish_reason` (OpenAI-compatible chat
# completions, Gemini), `stop_reason` (Anthropic), `stopReason` (the Bedrock Converse API), `done_reason` (Ollama).
_FINISH_KEYS = ("finish_reason", "stop_reason", "stopReason", "done_reason")
_OUTPUT_LIMIT_REASONS = ("length", "max_tokens", "max_output_tokens")


def finish_reason(msg) -> str | None:
    """Why a reply ended, as its provider reported it: the first of `_FINISH_KEYS` the message metadata holds, else,
    for a reply whose `status` is "incomplete" (the OpenAI Responses API), the `reason` of its
    `incomplete_details`. None when the metadata gives no reason."""
    meta = getattr(msg, "response_metadata", None) or {}
    for key in _FINISH_KEYS:
        if meta.get(key):
            return str(meta[key])
    details = meta.get("incomplete_details")
    if str(meta.get("status") or "").lower() == "incomplete" or details:
        reason = details.get("reason") if isinstance(details, dict) else getattr(details, "reason", None)
        return str(reason) if reason else "incomplete"
    return None


def cut_at_output_limit(msg) -> bool:
    """True for a reply that ended because the output-token limit was reached, in any provider's spelling: "length",
    "max_tokens", "MAX_TOKENS", an enum printed as "FinishReason.MAX_TOKENS", or "max_output_tokens" (also as the
    reason of an incomplete Responses-API reply). A reply whose metadata gives no reason at all is not known to be
    cut."""
    return (finish_reason(msg) or "").lower().rsplit(".", 1)[-1] in _OUTPUT_LIMIT_REASONS


def output_tokens(msg) -> dict:
    """{"output_tokens": n, "reasoning_tokens": n} as far as the reply's usage reports them ({} when it does not)."""
    usage = getattr(msg, "usage_metadata", None) or {}
    out = {}
    if usage.get("output_tokens") is not None:
        out["output_tokens"] = int(usage["output_tokens"])
    reasoning = (usage.get("output_token_details") or {}).get("reasoning")
    if reasoning is not None:
        out["reasoning_tokens"] = int(reasoning)
    return out


# ── default (no-arg) wrappers — env overrides for the standalone examples ──


def proposer():
    return chat_model(os.environ.get("PROPOSE_MODEL"), "generator")


def critic():
    return chat_model(os.environ.get("CRITIQUE_MODEL"), "critic")


def formatter():
    return chat_model(os.environ.get("FORMAT_MODEL"), "formatter")


_endpoint_key = endpoint_api_key   # earlier private name
