"""Loop budgets per workflow, and the run context a step of that workflow runs with.

The defaults come from the laptop runs of 1 December 2026 (docs/workflow_router.md): opencode solved the b_y task in
one session of 23-60 tool calls and 12-58 minutes; in the staged runs, 45-minute loops ended by their wall budget
while the servers were shared (35-170 s per call) and were enough at 15-20 s per call. A single-session step does
the whole task, so it gets about twice opencode's longest session; an open-ended analysis step gets more than a
staged step because it explores and makes figures.
"""

from __future__ import annotations

import dataclasses

DEFAULT_BUDGETS = {
    "single": {"engineer_loop_max_wall_s": 5400.0, "engineer_loop_max_tool_calls": 150,
               "engineer_loop_max_tokens": 12_000_000},
    "staged": {},
    "open": {"engineer_loop_max_wall_s": 3600.0, "engineer_loop_max_tool_calls": 120,
             "engineer_loop_max_tokens": 9_000_000},
}


def step_context(ctx, plan):
    """`ctx` for a step of `plan`: the `single` workflow runs its step with the loop engineer, and each workflow's
    budgets are a floor on the run's own engineer_loop_* values. `ctx` itself when nothing changes."""
    wf = getattr(plan, "workflow", None)
    if not wf:
        return ctx
    table = getattr(ctx, "workflow_budgets", None) or DEFAULT_BUDGETS
    update = {}
    for field, value in (table.get(wf) or {}).items():
        current = getattr(ctx, field, None)
        if current is None or value > current:
            update[field] = value
    if wf == "single" and getattr(ctx, "engineer_mode", "one_shot") != "loop":
        update["engineer_mode"] = "loop"
    return dataclasses.replace(ctx, **update) if update else ctx
