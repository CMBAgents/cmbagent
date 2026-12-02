"""The workflow layer: the router (`router.py`), the per-workflow loop budgets (`budgets.py`) and the independent
review (`review.py`). Off unless the caller opts in (`layer_on`): a run with the default context is the planner and
steps of before, with no extra model call and the same prompts."""

import os


def layer_on(ctx) -> bool:
    """True when the caller opted in: a workflow named (anything but "off"), or the loop engineer."""
    return getattr(ctx, "workflow", "off") != "off" or getattr(ctx, "engineer_mode", "one_shot") == "loop"


def review_on(ctx) -> bool:
    """The independent review runs when `final_review` says so, or, left at None, when the layer is on."""
    v = getattr(ctx, "final_review", None)
    return layer_on(ctx) if v is None else bool(v)


def remote_execution() -> bool:
    """True when steps run on a remote executor (`CMBAGENT_LG_REMOTE_EXECUTOR`): the loop engineer's shell would
    run model-written commands on the engine host, so loop mode is refused there."""
    return bool(os.environ.get("CMBAGENT_LG_REMOTE_EXECUTOR"))
