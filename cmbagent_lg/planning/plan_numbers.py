"""Numbers a planner wrote into a step that the task does not state (no model call).

A planner that recalls a table or a set of constants and writes it into a step's text hands the engineer an
unverified value with the authority of the plan: in one laptop run the planner listed tabulated points that the
cited table does not have, the engineer of a run without the working-habits section followed the plan, and the
delivered values were off by up to 15 %. The planner and the replanner are told to name a source instead of a value
(planning/templates/planner.yaml, deep_research/prompts.py); this check catches what they write anyway. A step with
`MIN_UNSOURCED` or more numbers that appear nowhere in the task text or the caller's instructions gets one more
bullet saying so and asking the engineer to take such values from the task, the inputs or the installed source.
Small integers (counts, step numbers) and digits inside names or paths are not counted.
"""

from __future__ import annotations

import re

from cmbagent_lg.prompt_utils import load_yaml

MIN_UNSOURCED = 3
_SMALL_INT = 10
_NUMBER = re.compile(r"(?<![\w./\\-])[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?(?![\w/\\]|\.\w)")
_NOTE = load_yaml("cmbagent_lg.workflow.templates", "workflow.yaml")["plan_numbers_note"]


def _values(text: str) -> list:
    out = []
    for m in _NUMBER.finditer(text or ""):
        try:
            out.append((m.group(0), float(m.group(0))))
        except ValueError:
            continue
    return out


def _known(value: float, known: set) -> bool:
    return any(abs(value - k) <= 1e-9 * max(1.0, abs(k)) for k in known)


def unsourced_numbers(step, source_text: str) -> list:
    """The numbers of `step` (sub-task and bullets) that `source_text` does not contain, in order, without repeats."""
    known = {v for _, v in _values(source_text)}
    seen, out = set(), []
    for text in [step.sub_task] + list(step.bullet_points or []):
        for raw, v in _values(text):
            if v == int(v) and 0 <= abs(v) <= _SMALL_INT:
                continue
            if _known(v, known) or raw in seen:
                continue
            seen.add(raw)
            out.append(raw)
    return out


def annotate_plan(plan, ctx):
    """`plan` with the unverified-numbers bullet added to each step that has `MIN_UNSOURCED` or more numbers the task
    does not state (unchanged steps otherwise; a step that already carries the bullet is left alone). `plan` itself
    when the workflow layer is off."""
    from cmbagent_lg.workflow import layer_on

    if not layer_on(ctx):
        return plan
    source = (getattr(ctx, "main_task", "") or "") + "\n" + (getattr(ctx, "planner_append_instructions", "") or "")
    steps, changed = [], False
    for s in plan.sub_tasks:
        nums = unsourced_numbers(s, source)
        marker = _NOTE.split("{numbers}")[1].strip()[:40]
        if len(nums) >= MIN_UNSOURCED and not any(marker in b for b in s.bullet_points or []):
            shown = ", ".join(nums[:8]) + (", ..." if len(nums) > 8 else "")
            note = " ".join(_NOTE.format(numbers=shown).split())
            s = s.model_copy(update={"bullet_points": list(s.bullet_points or []) + [note]})
            changed = True
        steps.append(s)
    return plan.model_copy(update={"sub_tasks": steps}) if changed else plan
