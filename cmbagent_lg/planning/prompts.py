"""Planning module prompts — loads `planner.yaml` and `plan_reviewer.yaml`,
renders them against a `PlanContext` via `str.format_map(SafeDict(...))`.
Missing placeholders render as empty strings (templates don't break mid-loop).
"""

from cmbagent_lg.context import PlanContext
from cmbagent_lg.prompt_utils import SafeDict, load_yaml


PLANNER_YAML = load_yaml("cmbagent_lg.planning.templates", "planner.yaml")
PLAN_REVIEWER_YAML = load_yaml("cmbagent_lg.planning.templates", "plan_reviewer.yaml")


def with_pack(text: str, ctx: PlanContext, how: str) -> str:
    """`text` followed by the data pack's index (`datapack.prompt_block`), or `text` itself when the run names no
    pack."""
    from cmbagent_lg.datapack import prompt_block

    block = prompt_block(ctx, how)
    if not block:
        return text
    return (text.rstrip() + "\n\n" if text and text.strip() else "") + block


def planner_instructions(ctx: PlanContext, recommendations: str) -> str:
    return PLANNER_YAML["instructions"].format_map(
        SafeDict(
            main_task=ctx.main_task,
            planner_append_instructions=with_pack(ctx.planner_append_instructions, ctx, "planner"),
            hardware_constraints=ctx.hardware_constraints,
            code_execution_timeout=ctx.code_execution_timeout,
            maximum_number_of_steps_in_plan=ctx.maximum_number_of_steps_in_plan,
            recommendations=recommendations or "(none yet — this is the first plan)",
            numbers_rule=numbers_rule(ctx, "**{}**\n\n\n   "),
        )
    )


def numbers_rule(ctx: PlanContext, wrap: str = "{}") -> str:
    """The rule against numbers recalled into steps, formatted with `wrap`, when the workflow layer is on; ""
    otherwise, so the default prompts are those of before."""
    from cmbagent_lg.workflow import layer_on

    if not layer_on(ctx):
        return ""
    from cmbagent_lg.prompt_utils import load_yaml

    rule = load_yaml("cmbagent_lg.workflow.templates", "workflow.yaml")["planner_numbers_rule"].strip()
    return wrap.format(rule)


# A sentence of the caller's planner instructions is not enough: the plan reviewer and the two
# replanners are not given them, and a replanned tail ended on a researcher step told to save its
# section to a file, which no attempt can do. The researcher and its step evaluator are told the
# same fact (`report_delivery` in `researcher/templates/`).
RESEARCHER_FILES_RULE = (
    "Researcher steps: the researcher's report is the step's deliverable and the harness saves it; "
    "the researcher has no tool that writes a file. A researcher step is never asked to save, write "
    "or export a file and names no output path: it says what the report must contain. A file the "
    "task needs is written by a step of an agent that runs code."
)


def researcher_files_rule(ctx: PlanContext, wrap: str = "{}") -> str:
    """`RESEARCHER_FILES_RULE` formatted with `wrap` when the run's team has a researcher, else ""."""
    agents = getattr(ctx, "available_agents", None) or []
    return wrap.format(RESEARCHER_FILES_RULE) if any(name == "researcher" for name, _ in agents) else ""


def plan_reviewer_instructions(ctx: PlanContext, proposed_plan: str) -> str:
    return PLAN_REVIEWER_YAML["instructions"].format_map(
        SafeDict(
            main_task=ctx.main_task,
            plan_reviewer_append_instructions=ctx.plan_reviewer_append_instructions,
            hardware_constraints=ctx.hardware_constraints,
            code_execution_timeout=ctx.code_execution_timeout,
            maximum_number_of_steps_in_plan=ctx.maximum_number_of_steps_in_plan,
            proposed_plan=proposed_plan,
        )
    )
