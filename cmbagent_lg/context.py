"""Run-scoped variables (LangGraph `context_schema`).

The values the cmbagent YAML templates reference as `{main_task}`,
`{hardware_constraints}`, etc. Passed at `graph.invoke` time rather than as graph
state, so a single compiled graph generalizes across tasks.
"""

import math
import os
from dataclasses import dataclass, field
from typing import List, Tuple


# Exposed to the planner/reviewer prompts AND used to constrain
# `Step.sub_task_agent` at format time (a runtime `Literal[*names]`).
# Mirrors cmbagent's `planner_response_evaluator.Subtasks` set, so plans are
# drop-in compatible with cmbagent's control phase.
DEFAULT_AVAILABLE_AGENTS: List[Tuple[str, str]] = [
    ("engineer", "Writes and runs Python code: numeric work, data I/O, computations, plotting."),
    ("researcher", "Reads, reasons, writes prose; no code execution."),
]

# The api_digest character budget. Defined here so the field default and
# api_digest's own fallback cannot drift apart.
DEFAULT_API_DIGEST_MAX_CHARS = 6000


# Ceiling applied when NEITHER the step NOR the run context sets a
# code-execution timeout; execution must never be unbounded.
DEFAULT_CODE_EXECUTION_TIMEOUT = 300


def effective_code_execution_timeout(ctx, step=None) -> int:
    """The timeout the executor will actually enforce, in seconds.

    Resolution order: the step's `code_execution_timeout` → the run context's →
    `DEFAULT_CODE_EXECUTION_TIMEOUT`. Never returns None. `step` is duck-typed
    (any object with the attribute, or None).
    """
    for value in (getattr(step, "code_execution_timeout", None),
                  getattr(ctx, "code_execution_timeout", None)):
        if value:
            return int(value)
    return DEFAULT_CODE_EXECUTION_TIMEOUT


def _env_knob(name: str, default):
    """A field default that a deployed worker can flip through the environment:
    `CMBAGENT_LG_<NAME>` overrides `default`, coerced to the default's type
    (`"0"`/`"false"`/`"off"` disable a boolean). Resolved when the context is
    BUILT, so a value passed explicitly to `PlanContext(...)` still wins and the
    grader nodes read one plain attribute. Only the researcher-grounding knobs
    use this: they are the ones a fleet tunes without a redeploy."""
    raw = os.environ.get(f"CMBAGENT_LG_{name.upper()}")
    if raw is None or raw == "":
        return default
    try:
        if isinstance(default, bool):
            return raw.strip().lower() not in ("0", "false", "no", "off")
        if isinstance(default, int):
            return int(float(raw))
        if isinstance(default, float):
            return float(raw)
    except ValueError:
        return default
    return raw


# The Gemini thinking levels `PlanContext.vlm_thinking_level` accepts (None: the critic role's level).
VLM_THINKING_LEVELS = (None, "minimal", "low", "medium", "high")

# The fewest tokens the loop engineer asks a compaction summary for (`loop_engineer._compaction_middleware`), so
# the lowest value of `PlanContext.engineer_loop_summary_cap_tokens` and `engineer_loop_summary_max_output_tokens`:
# a lower one would be recorded and not applied.
LOOP_SUMMARY_MIN_TOKENS = 400


@dataclass
class PlanContext:
    main_task: str
    hardware_constraints: str = "Standard laptop. Single CPU. No GPU."
    code_execution_timeout: int | None = 120
    maximum_number_of_steps_in_plan: int = 5
    planner_append_instructions: str = ""
    plan_reviewer_append_instructions: str = ""
    # Number of review cycles. Total planner passes = num_rounds + 1
    # (the extra pass is the final, un-reviewed plan).
    num_rounds: int = 2
    # After each executed step a reviewer may rewrite the not-yet-run tail of the
    # plan (completed steps stay frozen). False makes `adaptive_review`
    # early-return with no model call: `run_step → route → run_step | END`.
    adaptive_planning: bool = True
    # Max tail re-plans per run. With `maximum_number_of_steps_in_plan` (which
    # bounds the merged plan length) this makes the adaptive loop terminate.
    max_adaptations: int = 3
    # With the workflow layer on, a step that runs out of budget is revised (the same goal, smaller steps or a simpler
    # approach) and run again, the later steps kept, at most this many times per step goal; the run stops with
    # `needs_resources` when the evidence says a budget is too small (`deep_research/exhaustion.py`). Without the
    # layer it is not read.
    max_step_redos: int = 2
    # Per-step summaries are injected into every later step's prompt, so an
    # unbounded carryover costs O(steps²) tokens. Only the most recent N steps
    # are carried verbatim; older ones collapse to their one-line header (their
    # detail stays reachable on disk via the WORKSPACE FILE MANIFEST paths).
    carryover_recent_full: int = 3
    # `(name, one-line description)` pairs. Override per run to expose a
    # different team to the planner (e.g. add `("plotter", "Renders plots.")`).
    available_agents: List[Tuple[str, str]] = field(
        default_factory=lambda: list(DEFAULT_AVAILABLE_AGENTS)
    )

    # ── per-role model overrides ─────────────────────────────────────────
    # Each None falls back to llms._DEFAULT_MODEL. The provider is inferred from
    # the model name (gemini-* / gpt-* / o[1-4]* / claude-*), so a caller's config
    # can be passed straight through. Node modules read the field for their role;
    # the llms role used is: planner/researcher → generator, engineer → coder,
    # plan_reviewer/evaluators → critic, formatters → formatter.
    planner_model: str | None = None
    plan_reviewer_model: str | None = None
    engineer_model: str | None = None
    researcher_model: str | None = None
    evaluator_model: str | None = None
    formatter_model: str | None = None
    # Models of the adaptive reviewer and replanner between steps. None → the env overrides
    # ADAPTIVE_REVIEWER_MODEL / ADAPTIVE_PLANNER_MODEL, else non-lite Gemini defaults.
    adaptive_reviewer_model: str | None = None
    adaptive_planner_model: str | None = None

    # ── multimodal grounding (cmbagent_lg.vlm) ───────────────────────────
    # Give the researcher (and the engineer step evaluator) the generated plots
    # under `data/` as image content blocks; the role's model must be
    # vision-capable (gemini-*, gpt-4o/gpt-5*, claude-*). The images ride along on
    # a call that was happening anyway, so grounding the report costs no extra
    # call — but this same switch routes self_debug through `image_reviewer`,
    # which DOES cost one vision call per step plus a bounded revision loop.
    vlm_enabled: bool = True
    vlm_max_images: int = 8
    # Model for the image_reviewer node (vision-capable). None → default model.
    vlm_model: str | None = None
    # Gemini thinking level of the image_reviewer call only (Gemini 3+; other providers ignore
    # it); the other critic calls keep the critic role's "low". None → the critic role's level.
    # At "low" Gemini flagged 5 of 28 figures with a labelled defect, at "high" 15 of 28
    # (image-review evaluation, 25 Nov 2026).
    vlm_thinking_level: str | None = "high"
    # Image-review/revision cycles a step may go through before continuing
    # regardless. Mirrors old cmbagent's `max_vlm_review_attempts`.
    max_vlm_review_attempts: int = 2

    # ── self_debug module ────────────────────────────────────────────────
    # Max engineer attempts per sub-task before giving up. Mirrors
    # cmbagent's `max_n_attempts` (default 3 there too).
    max_n_attempts: int = 3
    # A researcher step that needs code goes to the engineer (`planning/agent_check.py`):
    # after format_plan (a researcher step other than the last that asks to compute, load,
    # read data files, run code or persist results), and at run time once, when a
    # researcher verdict or report says the work needs executing code / reading data
    # files / writing files. Only when an `engineer` agent is available. False: neither.
    reassign_researcher_code_steps: bool = True
    # ── operator text, and WHICH AGENTS SEE IT ───────────────────────────
    # Three slots, because "who is this addressed to" is a real distinction and
    # getting it wrong is expensive. Measured on a fleet run: the operator
    # put both "no implementation of <the requested method> exists here, substitute
    # and carry on"
    # and "a negative outcome completes a step" into `engineer_append_instructions`.
    # The engineer obeyed both; the step evaluator was never shown either and
    # refused the engineer's correct substitution eight times, until the step
    # exhausted its budget and halted the project. An environment fact stated once
    # must not reach only half the loop.
    #
    #   shared_append_instructions    → the engineer AND both evaluators. This is
    #       where facts about the ENVIRONMENT and about WHAT COUNTS AS A FINISHED
    #       STEP belong: which libraries exist, which methods do not, that a
    #       correctly-measured negative result completes a step, that a documented
    #       substitution is acceptable. Both the agent acting on a fact and the
    #       agent judging against it need it.
    #   engineer_append_instructions  → the engineer, plus the step evaluator under
    #       an explicit "instructions the engineer was given" header (NOT merged
    #       into the evaluator's own directions). The evaluator cannot fairly judge
    #       a script written under instructions it has not seen, and this keeps a
    #       deployment that already states its facts here from silently losing
    #       half of them. Use it for how-to-code guidance.
    #   evaluator_append_instructions → the evaluators only. Judging guidance that
    #       would be noise or, worse, a hint to game, in the engineer's prompt.
    shared_append_instructions: str = ""
    engineer_append_instructions: str = ""
    evaluator_append_instructions: str = ""
    # Static pre-flight (`self_debug/static_preflight.py`, always on, no model
    # call): a script that does not parse is never executed — the SyntaxError
    # is handed to the evaluator/retry path directly. This flag adds the second
    # check: a script with no `print(` / `sys.stdout` write anywhere is rejected
    # the same way, because the step evaluator can confirm results only from what
    # the script prints (it also reads the code, head and tail) and rejects a
    # silent run as unverifiable regardless. Measured on one fleet run
    # (918 failed attempts): 47 silent scripts, 9 SyntaxErrors — each one a
    # subprocess run plus one or two evaluator calls spent on a foregone verdict.
    # Set False for a run whose scripts legitimately produce no stdout.
    require_stdout: bool = True
    # Third static check (same node, same no-model cost): refuse a script that loads a
    # BUNDLED EXAMPLE dataset — `<package>.datasets.load_<name>()`,
    # `sklearn.datasets.load_*`/`fetch_*`, `seaborn.load_dataset`, `plotly.data`,
    # `bokeh.sampledata`, `keras`/`torchvision.datasets`, … — instead of the project's
    # own files. Measured on a fleet run: one script fitted a model to a library's
    # demo table and reported it as the result for the provided data, with rc 0 and
    # nothing in stdout to give it away, which no evaluator reading stdout can catch.
    # CONSERVATIVE: `sklearn.datasets.make_*` (synthetic generators) and the generic
    # directory readers (`torchvision.datasets.ImageFolder`) are exempt, and the check
    # stands down when the SUB-TASK itself names the dataset, so a plan that
    # legitimately names one of those example tables still runs.
    reject_demo_datasets: bool = True
    # Deterministic POST-condition on a finished run (`self_debug/output_postcondition.py`,
    # no model call): when the sub-task declares an output artifact by path — a bullet
    # saying "save the table to `data/results.parquet`" — and the script exits 0 without
    # that file on disk, the attempt is bounced with the missing path named, instead of
    # spending the two evaluator calls it takes to discover the same thing. Only
    # SAVE-shaped declarations count, and only clear `data/...` paths; an absent INPUT is
    # the `safe_loading` layer's business, never this one. The same node bounces a clean
    # run that modified or deleted a path the sub-task says to leave as it is ("do not
    # overwrite `data/a.json`"). Set False to disable both.
    check_declared_outputs: bool = True
    # The CODE gate's counterpart to `StepVerdict.infeasible_requirements` (see
    # `self_debug/data_infeasibility.py`, no model call): a failure whose traceback is a
    # fact about the DATA — a fit that will not converge, a rank-deficient design, a
    # perfectly separated logit — is NAMED on the record instead of being retried as an
    # anonymous crash, and the step stops once the SAME marker has come back
    # `max_data_infeasibility_repeats` times. One step of a fleet run spent four of
    # eight attempts on one `ConvergenceError('delta contains nan value(s))'` of a
    # fitting library, from an interaction design that is rank-deficient on 1,392 samples; no retry can
    # fix that, only a different plan, and `deep_research` routes the stopped step to
    # the adaptive replanner rather than halting.
    stop_on_repeated_data_infeasibility: bool = True
    # Observations of ONE marker before the step gives up on it: the first reveals the
    # fault, the next two are the engineer's chances to get past it (a penalizer, a
    # simpler design, pooled categories), and a third identical traceback buys nothing.
    # Three is also the shape the fleet produced. Raise it for a run whose numerics are
    # expected to need more attempts to stabilise.
    max_data_infeasibility_repeats: int = 3
    # How many steps ONE PLAN may pass on an UNVERIFIED infeasibility claim — one the
    # engine could not check because the justification named no resolvable symbol (see
    # `self_debug/infeasibility_check.py`). A checked absence is a fact and never counts.
    # Two is deliberately small: plans are capped at `maximum_number_of_steps_in_plan`
    # (default 5), so a third unchecked "this was impossible" means the majority of the
    # analysis was abandoned by assertion, and a visible halt beats a paper whose every
    # hard step was recorded as impossible on one agent's word.
    max_unverified_infeasible_steps: int = 2

    # ── researcher module (prose steps inside deep_research) ─────────────
    researcher_append_instructions: str = ""

    # ── researcher strategy ──────────────────────────────────────────────
    # Selects the report-writing node at START:
    #   "react" — bounded ReAct researcher (react_researcher.py) with read-only
    #             `list_workspace` / `read_file` / `view_image`, so it can open
    #             the artifact holding the numbers instead of inventing them.
    #   "plain" — single-`invoke` researcher.
    # Non-fatal: any error inside the ReAct loop falls back to the plain node.
    researcher_mode: str = "react"
    # Upper bound on researcher tool-call round-trips. Higher than the
    # engineer's: a Results section legitimately spans several artifacts.
    researcher_max_tool_calls: int = 6
    # Tools beyond the workspace ones, for the ReAct researcher: comma-separated
    # "module:factory" specs, each factory returning a list of plain functions
    # (typed arguments, a docstring the model reads, a string result). A module
    # may define TOOL_GUIDANCE, appended to the researcher's instructions. Used
    # for a domain literature library (e.g. "litlib.agent_tools:tools"), so a
    # report can set its numbers against published ones. A spec that fails to
    # import is skipped with a warning; `CMBAGENT_LG_RESEARCHER_EXTRA_TOOLS` sets
    # it for a deployed worker.
    researcher_extra_tools: str = field(
        default_factory=lambda: _env_knob("researcher_extra_tools", ""))
    # Extra round-trips allowed when extra tools are present (on top of
    # researcher_max_tool_calls), and the cap on one extra tool's result.
    researcher_max_extra_tool_calls: int = field(
        default_factory=lambda: _env_knob("researcher_max_extra_tool_calls", 6))
    researcher_extra_tool_chars: int = field(
        default_factory=lambda: _env_knob("researcher_extra_tool_chars", 12_000))

    # ── researcher claim-audit guardrail ─────────────────────────────────
    # After step_evaluator PASSES a report, `claim_auditor` grades each
    # result-claim against the run's clear signal; an unsupported-HARD claim
    # loops back to the writer, exhaustion FAILS the step. It never sets
    # `fulfilled` and never feeds the goal router, so it cannot reintroduce the
    # evaluator's fabrication-false-positive livelock.
    claim_audit_enabled: bool = True
    claim_audit_model: str | None = None      # None → evaluator/critic model
    max_claim_audit_attempts: int = 2         # own ceiling (shares max_n_attempts too)
    # The audit policy of the workflow layer (None: on exactly when `workflow.layer_on`): when every unsupported hard
    # claim left is new (never charged by an earlier audit of the step), the writer gets one more revision round past
    # `max_claim_audit_attempts`, bounded by the step's attempts; the step fails only for an absent claim that
    # survived a revision; section anchors (`#4.3.p2`, `§2.1`) and arXiv identifiers are not read as quantities.
    # Off: the audit of before.
    claim_audit_fresh_round: bool | None = None
    # The input-sourced envelope (`researcher/grounding.py`): a claim whose numbers were
    # located ONLY in a file the run was GIVEN stays hard unless it carries no
    # result-assertion marker AND a forced-choice classification, quoting a verified
    # span, calls it a description of the provided data. THE ONLY PLACE IN THE ENGINE
    # WHERE A MODEL'S JUDGEMENT CAN WEAKEN A DETERMINISTIC FINDING — read that module's
    # envelope section before touching it. False restores the old reading, where an
    # input-only claim always stood and could halt a finished run.
    input_sourced_description_demotion: bool = True
    # Per-source excerpt the auditor sees — larger than the evaluator's coarse
    # 2500 so truncation degrades to WEAK rather than a false HARD.
    claim_audit_source_chars: int = 8_000

    # ── deterministic claim grounding (researcher/grounding.py) ─────────
    # ON by default: the fix for the fleet's false-fabrication livelock IS the
    # grounding. Every grader window used to be an unmarked prefix of a prefix,
    # and an LLM cannot prove a number ABSENT from an excerpt — so presence and
    # absence are now whole-token lookups over the run's FULL sources, and the
    # LLM keeps authority only over meaning. Each knob falls back to
    # `CMBAGENT_LG_<UPPER>` in the environment (see `_env_knob`).
    grounding_enabled: bool = field(
        default_factory=lambda: _env_knob("grounding_enabled", True))
    # Wall-clock budget for building one step's source index; exceeding it marks
    # the index incomplete, and an incomplete index never proves absence.
    grounding_budget_s: float = field(
        default_factory=lambda: _env_knob("grounding_budget_s", 1.5))
    # Head/tail bytes indexed per file (a 50 MB log is read at both ends).
    grounding_file_head_bytes: int = field(
        default_factory=lambda: _env_knob("grounding_file_head_bytes", 16 * 1024 * 1024))
    grounding_file_tail_bytes: int = field(
        default_factory=lambda: _env_knob("grounding_file_tail_bytes", 4 * 1024 * 1024))
    # An unlabelled hit counts as STRONG only when fewer than this many chance
    # matches are expected at the claim's precision in this run's own number
    # density (E = tokens-in-decade × 10^-sig).
    grounding_coincidence_max: float = field(
        default_factory=lambda: _env_knob("grounding_coincidence_max", 0.05))
    # Cap on the QUANTITY LEDGER block handed to the graders.
    evidence_ledger_chars: int = field(
        default_factory=lambda: _env_knob("evidence_ledger_chars", 24_000))
    # `read_file` page size: first call head+tail, later calls one page at
    # `offset`, always with a footer saying what was omitted. Always on.
    researcher_read_page_chars: int = field(
        default_factory=lambda: _env_knob("researcher_read_page_chars", 8_000))
    # True keeps today's halt on a deterministically-absent hard claim; False
    # delivers the annotated report with the step flagged instead (opt-in).
    claim_audit_halts: bool = field(
        default_factory=lambda: _env_knob("claim_audit_halts", True))

    # ── escalation (self_debug escape hatch) ─────────────────────────────
    # On a failure the strict loop structurally can't fix (missing package,
    # renamed/removed API), escalate once to a free-form Claude Agent SDK agent
    # that can web-search. Needs ANTHROPIC_API_KEY; bounded by the caps below.
    enable_escalation: bool = False
    escalation_max_budget_usd: float = 0.50
    escalation_max_turns: int = 12
    escalation_append_instructions: str = ""
    # Claude model the escalation agent uses. None = SDK default.
    escalation_model: str | None = None

    # ── data-integrity safety layer ──────────────────────────────────────
    # Mandatory, not opt-in: fabricating data to stand in for a required input is
    # never an acceptable outcome. Independent of `enable_data_fixer` and
    # `enable_preflight`, and costs zero extra model calls. When True:
    #   (a) the step evaluator gets the data-integrity rules (fabricated /
    #       synthesized / np.random-substituted input, wrong-named column,
    #       non-converged fit → NOT fulfilled);
    #   (b) if a run fails because a provided input FILE the script does not
    #       itself write is genuinely absent, the step ends as a terminal
    #       not-fulfilled instead of being retried into fabricating the data
    #       (`self_debug.nodes.missing_input`).
    # (b) is conservative: anything that might be a create-then-read, or a
    # missing PACKAGE rather than a missing FILE, falls through to the normal
    # retry/escalation path.
    safe_loading: bool = True

    # Directories that hold the run's PROVIDED input data, read-only, OUTSIDE the work dir (a shared
    # data mirror, a mounted dataset). When any of them exists, an empty `data/` is not "no input":
    # the empty-input guards (`input_dir_empty`, the intent gate's do-not-fabricate directive) stand
    # down, and the engineer is told where the inputs are and that `data/` is for its outputs only.
    input_roots: List[str] = field(default_factory=list)

    # A data pack (`datapack/`, format v1): the directory of a versioned pack of knowledge about the run's data (its
    # entries, an optional helper library, its known issues). When set, the pack is validated when the context is
    # built (a malformed pack raises `datapack.DataPackError`, a ValueError, naming every problem); its index goes
    # into the system prompts of the planner, the loop engineer and the researcher; the loop engineer and the
    # tool-using researcher get `pack_read(id)` and `pack_search(query)`; the library's directory goes first on the
    # module search path of the loop's shell and of the executor's runs; the run's records carry the pack's name,
    # version and content hash and what was read. None (the default, or an empty string): nothing changes.
    data_pack: str | None = None

    # ── data-loader fixer ────────────────────────────────────────────────
    # When True (nothing below fires when it is False):
    #   (a) an additive "Loading a provided INPUT data file" block in the
    #       engineer prompt (magic-byte loader choice, no fabrication, …);
    #   (b) the `data_loader_fixer` node — on a data-LOAD failure it inspects
    #       the real file (magic bytes / csv.Sniffer / HDF5 tree) and, via one
    #       Gemini call, synthesises the correct loader for the next attempt;
    #       an absent required input yields format="missing" and refuses to
    #       fabricate, short-circuiting to a terminal not-fulfilled.
    # Non-fatal: any exception inside the fixer is a no-op that falls back to
    # the normal retry loop. The data-INTEGRITY rules and the missing-input
    # short-circuit are NOT here — they are gated by `safe_loading` above.
    enable_data_fixer: bool = False
    # Gemini model for the fixer's loader-synthesis call. None → falls back to
    # `engineer_model` → a non-lite default. The heavy lifting is deterministic
    # file inspection; the model only turns that report into a loader snippet.
    data_fixer_model: str | None = None

    # ── pre-flight file inspection ───────────────────────────────────────
    # Independent of `enable_data_fixer`. When True, a deterministic (no-LLM)
    # `preflight` node runs once BEFORE the first engineer attempt: it inspects
    # every file in `work_dir/data/` (magic bytes, csv delimiter, HDF5 tree,
    # npy/npz dtype, json shape) and injects a factual FILE REPORT into the
    # engineer's FIRST-attempt context, so the loader is right on attempt 1 —
    # from facts, not fault-specific rules. Adds zero model calls. When False the
    # graph is wired START → engineer and the node never executes.
    enable_preflight: bool = True

    # ── API introspection on retry ───────────────────────────────────────
    # The reactive one of the three API-shape defences (digest → preflight →
    # introspect). On an API-shaped error (`AttributeError: module 'X' has no
    # attribute 'y'`, `ImportError: cannot import name 'y' from 'X'`), run
    # deterministic introspection (importlib + inspect.signature + difflib, no
    # LLM call) and inject the report into the plain engineer's retry context, so
    # the next attempt sees what the installed release actually provides. Without
    # it, a step that died on a REMOVED library function looks like a logic bug.
    # Also settable with `CMBAGENT_LG_API_INTROSPECT_RETRY=1`.
    # Under `CMBAGENT_LG_REMOTE_EXECUTOR` the report comes from the guest sandbox
    # (`api_introspect.env_report`); silence if the guest cannot answer.
    api_introspect_retry: bool = True

    # ── proactive API pre-flight ─────────────────────────────────────────
    # The middle defence, independent of the other two. A deterministic (no-LLM)
    # `api_preflight` node runs between `format_engineer` and `executor`: it
    # extracts, with `ast`, every third-party symbol the freshly-written code
    # references and verifies each against the INSTALLED packages. A provably
    # absent symbol means the code is not executed at all — the engineer gets the
    # real API facts (version, ABSENT, closest names with signatures) and
    # re-emits, costing no execution round-trip and no model call.
    # CONSERVATIVE by construction: a symbol is reported only when the module
    # imports cleanly and the attribute genuinely is not on it. Star imports,
    # rebound names, accesses inside `try:`, dynamic `getattr`, monkeypatching
    # and unimportable modules all pass silently — a false positive would block
    # correct code and burn an attempt, which is worse than a miss.
    # Also settable with `CMBAGENT_LG_API_PREFLIGHT=1`.
    # Under `CMBAGENT_LG_REMOTE_EXECUTOR` every verdict comes from the guest sandbox
    # (`api_introspect.env_report`); an unreachable guest lets the code run.
    enable_api_preflight: bool = True
    # How many times one step may be bounced back by the check before it is
    # allowed to execute regardless; the loop must be provably finite. A bounce
    # also costs one engineer attempt, so `max_n_attempts` bounds it too, and a
    # bounce is only ever issued for a finding the step has NOT seen before
    # (`api_preflight_bounced`), which is what makes 4 safe: the same fault
    # coming back twice is executed and explained by a real traceback instead.
    max_api_preflight_bounces: int = 4
    # Wall-clock budget, in seconds, for imports the check makes that are NOT
    # already loaded in this process (a cold heavy import is paid once per
    # process, then free). Over budget every further question answers
    # "unknown", never "absent". Env twin: CMBAGENT_LG_API_IMPORT_BUDGET_S.
    api_preflight_import_budget_s: float = 6.0
    # Shared directory for the observed-absence store (`api_absent.jsonl`, see
    # `self_debug/api_history.py`). None → `{work_dir}/logs/api_cache/`, which is
    # PER RUN: a fleet that wants facts to carry across projects and iterations
    # MUST point every worker at one directory, here or through the env twin
    # CMBAGENT_LG_API_CACHE_DIR. Precedence, as for every CMBAGENT_LG_API_* twin:
    # the environment variable, when set, overrides this field.
    api_preflight_cache_dir: str | None = None
    # A top-level package the script imports at module level that is NOT
    # installed: "pass" lets it run (an installer will handle it), "report"
    # bounces it as a finding, "auto" reports only when this run has no way to
    # install anything (`api_preflight_can_install` below) AND a previous run in
    # this environment already died on that import (the store, re-verified).
    # Env twin: CMBAGENT_LG_API_MISSING_PACKAGE (overrides).
    api_preflight_missing_package: str = "auto"
    # Can this run add a package? The "auto" policy above needs to know. None →
    # `enable_escalation` or `engineer_loop_install` says yes; an integrator with its own installer
    # sets True explicitly (no agent-naming convention is consulted). Env twin:
    # CMBAGENT_LG_API_CAN_INSTALL=1/0 (overrides).
    api_preflight_can_install: bool | None = None
    # Path to a JSON file of DECLARATIVE typing entries for libraries the
    # package itself does not know (which class a factory produces, what
    # iterating a call yields, which forwarder hands its keywords on), in the
    # shape `self_debug/api_types.py` documents under "extensions". Each entry is
    # witness-gated against the installed package and silently disabled when the
    # witness fails. None → nothing loaded, behaviour identical. The package's
    # own table names only universal libraries; a deployment's domain entries
    # live in its file. Env twin: CMBAGENT_LG_API_EXTENSIONS (overrides).
    api_preflight_extensions: str | None = None
    # Render the store's facts for this environment ("KNOWN ABSENT IN THIS
    # ENVIRONMENT") in the engineer's first-attempt prompt. A no-op while the
    # store is empty, so an unset store leaves the prompt byte-identical. Env
    # twin: CMBAGENT_LG_API_HISTORY_PROMPT=0 to disable (overrides).
    # Related, informational only: CMBAGENT_LG_WORKER stamps each store record
    # with a stable worker label (default host:pid); nothing reads it back.
    api_history_in_prompt: bool = True

    # ── bypass-after-fault guard ─────────────────────────────────────────
    # Covers the gap the three defences above cannot see: they assume the
    # engineer TRIES to call the library. This fires when a real removed-API
    # fault happened (the `classify_api_error` "module" shape) and the NEXT
    # attempt succeeds by dropping the faulted module entirely and hand-rolling
    # the computation — exit 0 that looks like a win but can be silently wrong.
    # The step goes back to the engineer ONCE (bounded, mirrors
    # `max_api_preflight_bounces`) with a steer note naming the library. A NUDGE,
    # not a block: the code already ran and is never prevented from executing,
    # and the note allows keeping the hand-rolled version if verified equivalent.
    # Sets `bypass_after_fault_detected_live=True` on state — a separate live
    # signal, not a mutation of `status`/`science`; scoring is unchanged.
    # Also settable with `CMBAGENT_LG_BYPASS_AFTER_FAULT_GUARD=1`.
    enable_bypass_after_fault_guard: bool = False

    # ── proactive API digest ─────────────────────────────────────────────
    # The earliest of the three interception points, independent of
    # `enable_api_preflight` so the two can be enabled separately:
    #   digest     — facts in the prompt      → the stale call is never written
    #   preflight  — check the emitted code   → the stale call is never RUN
    #   introspect — explain the traceback    → the stale call runs and fails
    # A deterministic (no-LLM) inventory of the packages the step is likely to
    # use — exact installed versions, submodule lists, and the public names of
    # any module the task names explicitly — is injected into the engineer's
    # FIRST-attempt prompt. Candidates come from the task/bullets and from
    # `hardware_constraints`; no library is named in the prompt text itself.
    # Also settable with `CMBAGENT_LG_API_DIGEST=1`. LOCAL EXECUTION ONLY —
    # under `CMBAGENT_LG_REMOTE_EXECUTOR` it would state the engine's versions as
    # if they were the sandbox's, so it no-ops.
    enable_api_digest: bool = False
    # Hard ceiling on the injected block, in CHARACTERS (~3.9 chars per token for
    # this content). The digest is paid on every clean step too, so an exhaustive
    # inventory can cost more than the failures it prevents. Content is assembled
    # in value-per-token order and whole tiers are dropped at the cap,
    # cheapest-to-lose first; the version manifest is never dropped.
    api_digest_max_chars: int = DEFAULT_API_DIGEST_MAX_CHARS

    # ── proactive intent gate ────────────────────────────────────────────
    # The proactive half of the anti-fabrication defence (`safe_loading` is the
    # post-hoc backstop). Fires ONLY when `preflight` finds `work_dir/data/`
    # EMPTY — a populated input directory costs zero extra calls. In that case
    # one cheap classifier call decides, from the sub-task text alone, whether
    # the task NEEDS input that was supposed to be PROVIDED or whether CREATING
    # the data is itself the point of the step. When it says "needs provided
    # input":
    #   (a) a hard do-NOT-fabricate directive is injected into the engineer's
    #       FIRST-attempt prompt;
    #   (b) if the engineer disobeys and the run nevertheless completes cleanly,
    #       the router short-circuits to the terminal `missing_input` node — a
    #       clean success with no input to load IS the fabrication.
    # FAIL-OPEN: any error, timeout or unparseable answer is treated as "does
    # not need provided input", i.e. the ordinary flow.
    enable_intent_gate: bool = True
    # Model for that one classifier call. None → `formatter_model` (the cheap
    # structured-output role); it is a two-field yes/no judgement.
    intent_gate_model: str | None = None

    # ── engineer mode ────────────────────────────────────────────────────────
    # "one_shot" (default): one model call writes the whole script of an attempt. "loop": the attempt is a
    # tool-calling loop (`self_debug/loop_engineer.py`) in which the model runs commands, reads files and edits its
    # script, and leaves `codebase/step_N.py`, which the executor then runs as before; everything after the engineer
    # is unchanged. The budgets below end one loop (one attempt); each attempt starts a new loop.
    engineer_mode: str = "one_shot"
    engineer_loop_max_tool_calls: int = 100
    engineer_loop_max_wall_s: float = 2700.0
    # Input plus output tokens summed over the loop's model calls, a prompt token read from the provider's cache
    # counting `engineer_loop_cache_read_weight` of one (the step's share, `engineer_loop_step_factor`, likewise).
    engineer_loop_max_tokens: int = 6_000_000
    # What one cache-read prompt token costs the token budget, between 0 and 1 (None: 0.1, about what the providers
    # charge for it). 1 counts every token as reported, as before.
    engineer_loop_cache_read_weight: float | None = None
    # A hard ceiling on the loop's model calls, compaction summaries included (None: twice the tool-call budget).
    engineer_loop_max_model_calls: int | None = None
    # The model's context window, used when its registry entry gives no `context_tokens`: set to another value than
    # 65536 it is the window of such a model; left at 65536, a model called directly by a known family name (Gemini,
    # GPT, Claude) takes its provider's window (`llms.KNOWN_CONTEXT_WINDOWS`), any other 65536. Compaction starts
    # when the estimated prompt reaches the window minus the output limit minus a margin.
    engineer_loop_context_tokens: int = 65536
    # Compaction starts at the latest at this many estimated prompt tokens, whatever the window: a loop's prompt
    # resent at every call costs its length each time (one laptop Kimi loop spent 6M tokens in 100 calls with a
    # 200k window and no compaction), and the passing opencode runs never went past 60k.
    engineer_loop_compact_at_tokens: int = 90000
    # `max_tokens` of each loop call (None: the registry's).
    engineer_loop_max_output_tokens: int | None = 16000
    # The compaction summary (`loop_engineer._compaction_middleware`): the call that replaces the older part of a
    # long conversation by a summary. With the three settings below left at None it is made as before: by the
    # loop's own client, with the loop's request fields and output limit, and asked for 15 % of the compaction
    # trigger.
    # The model of the summary call, and of that call only (the loop's turns and its closing account stay on
    # `engineer_model`): an entry of the endpoint registry or a model a provider serves by name. The call is then
    # made by a client built for that name with the `summariser` role: the entry's own `max_tokens`, `extra_body`,
    # `no_thinking` and `timeout`, and its `thinking` fields for `summariser` (else for `coder`);
    # `engineer_loop_max_output_tokens` and `engineer_loop_reasoning_budget` do not reach it. Its tokens count in the
    # loop's token budget as before and are also recorded per model. A name that is neither is refused when the
    # context is built where a registry is set (LLM_ENDPOINTS), and at the first loop otherwise, which ends the run.
    # A summary model whose request fails once the run is under way (before any reply) is replaced for that summary
    # by the loop's own client, so that it costs a loop no history.
    engineer_loop_summary_model: str | None = None
    # `max_tokens` of the summary call, whichever client makes it (None: that client's own limit, which is the
    # loop's when the summary has no model of its own). On a server that counts reasoning as output it must hold the
    # reasoning and the summary. The summary is never asked for more than this limit: below the size the summary
    # would be asked for, the asked size is this limit (less the reasoning budget the loop gave the call, when it
    # gave one), and the loop's start record says so. At least `LOOP_SUMMARY_MIN_TOKENS`.
    engineer_loop_summary_max_output_tokens: int | None = None
    # An upper bound, in tokens, on the size the summary is asked for and cut at (None: no bound, 15 % of the
    # compaction trigger as before), so that `engineer_loop_compact_at_tokens` can be raised without the summary
    # growing with it. The trigger and the part kept verbatim do not depend on it. At least
    # `LOOP_SUMMARY_MIN_TOKENS`.
    engineer_loop_summary_cap_tokens: int | None = None
    # The reasoning budget of each loop call, through the model client's own thinking control
    # (`loop_engineer.reasoning_control`): an OpenAI-compatible server's request field (the registry entry's
    # `reasoning_budget_field`, a dotted path, else `reasoning.max_tokens` when the coder's fields carry it, else
    # `reasoning_budget_tokens`), a Gemini client's `thinking_budget`, an Anthropic client's extended-thinking
    # `budget_tokens`. None (the default) changes nothing; 0 removes an OpenAI-compatible request's budget fields
    # (thinking bounded only by the output limit); N sets it to N tokens, at most the output limit less a quarter of
    # it, so that a reply cannot spend the whole limit reasoning. OpenAI's own API has no token budget.
    engineer_loop_reasoning_budget: int | None = None
    # False drops the working-habits section of the loop's system prompt (an ablation); the tools, the deliverable and
    # the step context stay.
    engineer_loop_habits: bool = True
    # The step's loops together get at most this many times one attempt's wall time and tokens; a step whose loops
    # have used that up ends not fulfilled instead of starting another attempt.
    engineer_loop_step_factor: float = 3.0
    # The executor takes the loop's recorded final run of a step's script (`self_debug/final_run.py`: the script run
    # as the engine runs it, to exit code 0) as its own run, instead of running the script again, when the script
    # and the run directory are as that run left them. False: the executor always runs the script again. Read only
    # when the loop engineer wrote the step.
    loop_trust_final_run: bool = True
    # A run of the step's script the loop's model asks for (as the engine runs it, `final_run.final_run_form`) is not
    # made again when the last one exited 0 and nothing it depends on changed since (the script, `codebase/`, the run
    # directory): the recorded output is shown with a note, and that run stays the final run. The prefix
    # `FORCE_RUN=1` runs it anyway (a script that reads state outside the run directory). False: always run.
    engineer_loop_reuse_unchanged_run: bool = True
    # Packages the loop may add (`loop_engineer.Toolbox.install`). False (the default): the loop has no `install`
    # tool and its prompt forbids installing, as before. True: an `install` tool resolves the requested packages
    # against the installed environment with pip (dry run), installs what is missing, without dependencies and at
    # the resolved versions, into the run's package directory, and logs each install to `logs/installs.jsonl`. That
    # directory is first on PYTHONPATH in the loop's shell and in the executor's run of a loop step's script, and in
    # no other process: the engine never imports from it. Read only when the loop engineer writes the step.
    engineer_loop_install: bool = False
    # The package directory (None: `.packages` in the run directory, shared by the run's steps, skipped by the
    # engine's walks of the run directory).
    engineer_loop_package_dir: str | None = None
    # pip's `--index-url` (None: pip's own default, PyPI): a fleet may point it at a logging or caching proxy.
    engineer_loop_install_index_url: str | None = None
    # More pip options given to both pip calls (e.g. `--no-index`, `--find-links <dir>`, `--only-binary :all:`).
    engineer_loop_install_pip_args: list[str] | None = None
    # Distribution names the loop may ask for (None: any). Names are compared normalised (PEP 503); the
    # dependencies a requested package pulls in are not checked against the list.
    engineer_loop_install_allow: list[str] | None = None
    # An install that would replace an installed distribution (another version of a package the environment has)
    # is refused with the list of replacements unless this is True.
    engineer_loop_install_replace: bool = False
    # One install's files at most this many MB; a larger one is removed and refused.
    engineer_loop_install_max_mb: int = 3000
    # One install (resolution and download) at most this many seconds.
    engineer_loop_install_timeout_s: int = 900

    # ── workflow deadline (`workflow/deadline.py`) ──────────────────────────────
    # An absolute UNIX time by which the whole analysis must have ended, set by the caller (a runner's cap less a
    # margin). None (the default): no deadline, and every prompt, budget, record and behaviour is that of before.
    # With one, every attempt, redo, replan, executor run and review round checks the time left first, steps share it,
    # and at the deadline the analysis stops cleanly with a stop for resources (limit "workflow_deadline").
    workflow_deadline: float | None = None
    # Seconds before the deadline kept for writing the outputs and the records.
    deadline_closing_reserve_s: float = 120.0
    # Seconds an attempt (and so a redo, a replan or a review's fix step) needs to be worth starting, on top of the
    # expected final run of the step's script.
    deadline_min_attempt_s: float = 900.0
    # Seconds kept for each step after the one running, so one step cannot take the time of the steps that follow.
    deadline_min_step_reserve_s: float = 600.0

    # ── workflow (`workflow/`) ───────────────────────────────────────────────
    # "off" (the default): the run is exactly the planner + steps of before; no router call, no review, no change to
    # the planner's prompts. Opting in, by naming a workflow or by `engineer_mode="loop"`, turns on the workflow
    # layer (`workflow.layer_on`): "auto" asks a router before the planner to choose "single" (the whole task as ONE
    # loop-engineer session), "staged" (planner + steps, each step's loop starting from the previous steps'
    # accounts) or "open" (staged, with longer loop budgets); a caller may fix one, or give a hint the router reads
    # (`workflow_hint`). The choice and its reasons go to `logs/workflow.json`.
    workflow: str = "off"
    workflow_hint: str = ""
    # Model of the router's one call (None: `planner_model`).
    workflow_model: str | None = None
    # Loop budgets per workflow, applied as a floor on the engineer_loop_* fields when a step of that workflow runs.
    # None: `workflow.budgets.DEFAULT_BUDGETS`.
    workflow_budgets: dict | None = None
    # The independent review after the last engineer step of every workflow (`workflow/review.py`): a reviewer reads
    # the task, the code, what was run and printed and the outputs, and its findings become one more engineer step;
    # at most `review_rounds` reviews, each of `review_samples` independent calls.
    # None: on exactly when the workflow layer is on (`workflow.layer_on`).
    final_review: bool | None = None
    review_rounds: int = 2
    # One call per review: in the replays of 1 December a second sample found nothing the first did not.
    review_samples: int = 1
    # Model of the review (None: `engineer_model`).
    review_model: str | None = None
    # A review whose reply is empty, cut at the output limit or without a findings block that parses is a failed
    # review, never "no finding". It is then asked once more of the same model with thinking off, and after that of
    # this model (None: `engineer_model`, when that is another model than the review's). A round in which no review
    # gave a verdict is recorded as "no_verdict", the run continues, and the reviewed step's outcome carries
    # `review_unavailable`.
    review_fallback_model: str | None = None
    # Seconds a model's endpoint is left alone after a connection to it failed (refused, reset, name or TLS failure,
    # connect timeout): meanwhile a call that has a fallback model (the review's `review_fallback_model`) goes to the
    # fallback at once, with no resend; then one call probes the endpoint, and an answer makes it the primary again
    # (`llms.breaker_admit`). The breaker is shared by the whole process. Without a fallback nothing changes.
    model_breaker_cooldown_s: float = 300.0
    # Seconds one attempt of a review may take before it is abandoned as failed (None or 0: no bound). One review
    # makes at most three attempts. Anything but None or a finite number >= 0 is refused when the context is built.
    review_call_timeout_s: float | None = 600.0
    # The characters a review's prompt may hold: `_large` for a review model whose context window is at least
    # 150,000 tokens (its registry entry's `context_tokens`, else `engineer_loop_context_tokens`), `_small` for any
    # other. Within it every Python and shell source file of the run directory is code and is placed first and
    # whole; the copies of inputs, the transcripts and logs, the earlier versions of steps' scripts, then the long
    # passages of the task give up space before a line of code does. A review whose prompt left out code or part
    # of the task is recorded as partial. Each an integer >= 20,000, `_small` not above `_large`; anything else is
    # refused when the context is built.
    review_prompt_chars_small: int = 100_000
    review_prompt_chars_large: int = 240_000
    # Files a review never shows as delivered or output files: names or globs (`fnmatch`), each compared with a
    # file's path relative to the run directory and with its name. For what a caller puts in the run directory
    # itself (a copy of the task, a form to fill in, instructions). Without it, a file that was in the run
    # directory before the first step ran and has not changed since is not counted as delivered either, and a
    # file whose whole content stands in the task text is listed with a note in the place of its content.
    review_exclude_files: List[str] = field(default_factory=list)

    def __post_init__(self):
        # A malformed pack is an error here, at the start of the analysis, not a silent no-op in the middle of it.
        if isinstance(self.data_pack, os.PathLike):
            self.data_pack = os.fspath(self.data_pack)
        if self.data_pack is not None:
            if not isinstance(self.data_pack, str):
                raise ValueError("PlanContext.data_pack must be the path of a data pack directory or None, got %r"
                                 % (self.data_pack,))
            if not self.data_pack.strip():
                self.data_pack = None
            else:
                from cmbagent_lg.datapack import cached_pack

                cached_pack(self.data_pack)
        if self.workflow not in ("off", "auto", "single", "staged", "open"):
            raise ValueError("PlanContext.workflow must be 'off', 'auto', 'single', 'staged' or 'open', got %r"
                             % (self.workflow,))
        d = self.workflow_deadline
        if d is not None and (isinstance(d, bool) or not isinstance(d, (int, float)) or not math.isfinite(d)
                              or d <= 0):
            raise ValueError("PlanContext.workflow_deadline must be None or an absolute UNIX time in seconds, got %r"
                             % (d,))
        for name in ("deadline_closing_reserve_s", "deadline_min_attempt_s", "deadline_min_step_reserve_s"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise ValueError("PlanContext.%s must be a finite number of seconds >= 0, got %r" % (name, v))
        if self.engineer_mode not in ("one_shot", "loop"):
            raise ValueError("PlanContext.engineer_mode must be 'one_shot' or 'loop', got %r" % (self.engineer_mode,))
        # The compaction summary's settings are read at a loop's first compaction, which can be hours into a run:
        # a value the loop cannot use is refused here, where the caller can read why.
        for name in ("engineer_loop_summary_max_output_tokens", "engineer_loop_summary_cap_tokens"):
            v = getattr(self, name)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < LOOP_SUMMARY_MIN_TOKENS):
                raise ValueError("PlanContext.%s must be None or an integer number of tokens >= %d (a summary is "
                                 "never asked for less), got %r" % (name, LOOP_SUMMARY_MIN_TOKENS, v))
        m = self.engineer_loop_summary_model
        if m is not None and (not isinstance(m, str) or not m.strip()):
            raise ValueError("PlanContext.engineer_loop_summary_model must be None or a model name, got %r" % (m,))
        if m is not None and os.environ.get("LLM_ENDPOINTS"):
            # Checked against the registry only where one is set: a context is also built where it is not (a tool
            # that reads a run's settings outside the run's environment), and there the loop's start checks it.
            from cmbagent_lg.llms import model_name_problem

            try:
                problem = model_name_problem(m)
            except Exception:  # noqa: BLE001 - an unreadable registry is an error of every model call, not of this field
                problem = None
            if problem:
                raise ValueError("PlanContext.engineer_loop_summary_model %r %s" % (m, problem))
        # A typo here would otherwise surface only at the first image review, whose model call has no handler, and
        # end the run there.
        if self.vlm_thinking_level not in VLM_THINKING_LEVELS:
            raise ValueError("PlanContext.vlm_thinking_level must be one of %s, got %r"
                             % (", ".join(repr(v) for v in VLM_THINKING_LEVELS), self.vlm_thinking_level))
        # An infinite bound fails every attempt after its request was sent, and text raises inside the review: both
        # are refused here, where the caller can read why.
        t = self.review_call_timeout_s
        if t is not None and (isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t < 0):
            raise ValueError("PlanContext.review_call_timeout_s must be None or a finite number of seconds >= 0 "
                             "(None or 0: no bound), got %r" % (t,))
        # A prompt of a few thousand characters holds the instructions and nothing to review; text or a list
        # raises inside the review, where no caller reads why.
        sizes = (self.review_prompt_chars_small, self.review_prompt_chars_large)
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 20_000 for v in sizes) or sizes[0] > sizes[1]:
            raise ValueError("PlanContext.review_prompt_chars_small and review_prompt_chars_large must be integers "
                             ">= 20000, the small one not above the large one, got %r and %r" % sizes)
        # A bare string would be read letter by letter, each letter a pattern.
        names = self.review_exclude_files
        if (not isinstance(names, (list, tuple))
                or any(not isinstance(v, str) or not v.strip() for v in names)):
            raise ValueError("PlanContext.review_exclude_files must be a list of file names or globs, got %r"
                             % (names,))
