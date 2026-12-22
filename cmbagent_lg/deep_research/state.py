"""Graph state for the deep_research orchestrator (see `graph.py` for the wiring).

`step_summaries` accumulates one block (header + executed code + stdout, or the
report) per *completed* step. Combined with a freshly-scanned workspace file
manifest, this is what the agent at step N+1 sees in its prompt so it can
`from step_1 import …` or load `data/foo.csv`. `step_outcomes` is the structured
per-step result reported at the end and consulted by the router.

The adaptive-planning fields are only set when `PlanContext.adaptive_planning` is
on; `adaptive_review` early-returns otherwise:

    adaptive_review   the latest reviewer verdict (routes the conditional edge)
    raw_tail          the replanner's PROSE tail, before the formatter structures it
    new_tail          the structured replanned tail, before it is merged
    adaptive_history  one record per applied revision {after_step, recommendations, …}
"""

import operator
from typing import TypedDict, List, Optional, Annotated

from cmbagent_lg.planning.schemas import Plan
from cmbagent_lg.deep_research.schemas import AdaptiveReview
from cmbagent_lg.timing import NodeTiming


class DeepResearchState(TypedDict, total=False):
    # Input / mutable plan (the tail may be rewritten mid-run when adaptive).
    plan: Plan
    work_dir: Optional[str]

    # 1-based plan-step pointer.
    step_index: int

    # Accumulated across the loop.
    step_summaries: List[str]   # one block per completed step
    # {step_number, fulfilled, attempts, escalated, reason?, ...}; `grace_attempt: True`
    # and `grace_reason` on a step that used its one extra attempt (`attempts` is then
    # at most `max_n_attempts + 1`).
    step_outcomes: List[dict]

    # Adaptive-review branch (only set when adaptive planning is enabled).
    adaptive_review: Optional[AdaptiveReview]
    raw_tail: Optional[str]
    new_tail: Optional[Plan]
    adaptive_history: List[dict]
    # Steps that ran out of budget and were revised (`nodes.redo_step`, workflow layer only): one record per try that
    # failed {step, goal, round, reason, evidence, replaced_by, outcome}; also `logs/redo_history.json`.
    redo_history: List[dict]
    # The workflow deadline (`workflow/deadline.py`), only with `PlanContext.workflow_deadline`: when the first step
    # started, what the deadline skipped ({"what", ...}: an attempt, a redo, a replan, a review round, a step), and the
    # record of the stop at the deadline (`deadline.stop_record`).
    workflow_started_at: float
    deadline_events: List[dict]
    deadline_stop: dict
    # Set by a review made alone at the deadline that found something it had no time to fix
    # ({"round", "after_step", "findings", "fix_estimate_s", "seconds_left"}): the run goes to `deadline_stop`.
    deadline_review_unapplied: dict

    # The independent review (`workflow/review.py`): reviews done, whether the last one inserted a step, whether
    # a round ended without a verdict from any model (the work then went on unreviewed), and whether the review
    # that answered "ok" had not seen everything (code or part of the task left out of its prompt, or parts it
    # named).
    review_rounds_done: int
    review_inserted: bool
    # Set by the first step of an invoke: what an earlier pass's review left in the run directory has been settled
    # (`review.at_start`), once.
    resume_settled: bool
    # The review round whose copy of the outputs (`logs/pre_review_K/`) is this pass's: the review node took it in
    # this invoke, or the invoke starts at that round's fix step or put it back. Only that fix step starts from its
    # copy (`nodes._start_fix_step`).
    fix_copy_round: int
    review_unavailable: bool
    review_partial: bool

    # Per-node wall-clock, concatenated by operator.add.
    node_elapsed_s: Annotated[List[NodeTiming], operator.add]
