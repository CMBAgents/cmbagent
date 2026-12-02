# Workflow router, independent review and carried state

## What changed

| Part | Where | What it does |
|---|---|---|
| Router | `cmbagent_lg/workflow/router.py`, first node of the planning graph | Reads the task, the caller's planner instructions, the agents and the top level of the input roots; chooses `single`, `staged` or `open` with two to four reasons. `PlanContext.workflow` fixes the choice, `workflow_hint` informs it, a failed call falls back to `staged`. The choice rides on the plan (`Plan.workflow`, `Plan.workflow_reasons`) and is written to `logs/workflow.json`. |
| `single` | router | No planner: one engineer step, "do the whole task in one working session", run by the loop engineer. |
| `staged` | planner + `deep_research` as before | Each step's loop starts from the accounts of the previous steps' loops (below). |
| `open` | as `staged` | Longer loop budgets for open-ended analyses (implement, explore, make figures, interpret, final write-up). |
| Budgets | `cmbagent_lg/workflow/budgets.py` | Per workflow, a floor on the `engineer_loop_*` settings: `single` 150 tool calls and 90 min per attempt, `open` 120 and 60 min, `staged` the defaults (100 and 45 min). `single` also turns the loop engineer on. |
| Independent review | `cmbagent_lg/workflow/review.py`, node `independent_review` after `run_step` | After the last engineer step of the plan is fulfilled, a reviewer reads the task (with the caller's instructions), the scripts with line numbers, the loop transcripts or step logs, the small outputs, the delivered files and the accounts. Its findings (at most 6, each with evidence and the fix or check) become one more engineer step, before any final report step. At most `review_rounds` (2) reviews of `review_samples` (2) calls each; a review without findings ends them. `logs/review_round_K.json`. |
| Carried state | `self_debug/nodes._previous_step_accounts`, loop prompt | Every loop ends with an account (its final message, or a tool-less wrap-up call when a budget ended it). The next step's loop gets the latest account of each earlier step: files, functions, values read from sources, checks done. |
| Numbers in plans | planner and replanner prompts; `planning/plan_numbers.py` | The planner and replanner are told to name a number's source (the task, an input file, an installed library) instead of writing it from memory. A step with three or more numbers the task does not state gets a bullet saying they are unverified and where to take such values from. |

## Workflow types

Three types, defined by what the task asks for rather than its subject:

- **single**: one computation, or a few tightly linked ones, whose deliverables are named in advance and which one
  engineer with tools can do in one session. The benchmark tasks are this: fixed values in one answer file, inputs
  described. Splitting them into steps made every step rediscover the context (each laptop step's loop spent its
  first 10-20 calls re-reading the task and re-probing the same packages) and turned a 12-58 min opencode session
  into 2-6 h of staged loops.
- **staged**: dependent stages with intermediate artefacts that each need a session, several heavy products, or a
  separate written report required by the caller. Denario's results stage with a fixed method is this.
- **open**: an open-ended analysis written up at the end. Denario's results stage when the method is to be explored;
  it differs from staged only in its budgets.

A task that requires a final report by a separate writer is never `single`: Denario's planner instructions require
the last step to be the researcher's Results section, and the router reads them.

## Router choices on the dev tasks and Denario inputs

Run with `~/cmb-runs/harness/router_eval.py` (no hint, `workflow="auto"`), 1 December 2026:

| Input | Kimi K3.1 Pro | DeepSeek v4.1 flash |
|---|---|---|
| b02-1, b04-5, b07-1, b09-2, b12-3, b13-1, b16-4 | single (all 7) | single (all 7) |
| b02-5 | staged: "two independent heavy products: full-sky map spectra for four runs and Limber integrations for seven runs" | single |
| m04-1, m07-1, m14-1, m15-1 | single | not run (server unreachable; the call fell back to staged) |
| Denario Project1 (activity windows, deep model) | staged: four dependent stages the caller mandates | not run |
| Denario Project2 (efficiency analysis) | staged: predetermined pipeline with dependent stages | not run |
| Denario Project0 (EDA of a price series) | open: in-depth research, plots and insights, no predetermined answers | not run |
| Laptop Denario rentals project (`~/cmb-runs/denario/rentals`) | staged: the researcher's Results step must follow the engineer's work | - |

The one disagreement (b02-5) is a task where both readings are defensible; a caller who knows its tasks are single
sessions can say so with `workflow_hint` or fix `workflow`.

## Budgets: the evidence

| Observation (laptop, 1 December) | Consequence |
|---|---|
| opencode, b_y task, one session: 23-60 tool calls, 12-58 min | `single`: 150 calls, 90 min per attempt (about twice opencode's longest) |
| Staged loops, 4-5 cases on two DeepSeek servers: 35-170 s per model call, most 45-min loops ended by the wall budget | the wall budget binds under load; per-step staged budget not raised (at 15-20 s per call 45 min is 130-180 calls, beyond the tool budget) |
| Kimi loops: 7-56 s per call, but up to 40 min of a loop in its own accuracy runs | wall time is spent in tools for Kimi; the habits section asks for checks in proportion to the budget |

## Caller overrides

- Benchmark: `PlanContext(workflow="auto")` by default; `workflow_hint="one answer file per task"` or
  `workflow="single"` to fix it. `final_review` is on by default; the review uses `review_model` (default: the
  engineer's model on its own server).
- Denario: no change needed. `Experiment(extra_context={"engineer_mode": "loop", "workflow": "auto"})` passes the
  settings; the router reads Denario's planner instructions (final researcher step) and chooses staged or open; the
  review runs before the final researcher step, so the Results section is written from the reviewed outputs.

## Laptop results (1 December 2026)

b_y sub-task of b12-3 (`~/flamingo-data-meta/opencode_b12-3/tasks/t1_by.md`), `workflow="auto"`, under the
opencode sandbox profile, scored with the opencode runs' scorer (tolerance 4e-3). DeepSeek: one case per server at a
time. The router chose `single` in every run.

| Run | Answer (max rel. error) | Wall | First correct answer on disk | Review |
|---|---|---|---|---|
| Kimi wf_r1 | pass, 7e-5 | 15 min | 9 min | 2 reviews, no finding |
| Kimi wf_r2 | pass, 6e-5 | 21 min | 14 min (the loop's first answer was 70 % high; it found the error itself) | 2 reviews, no finding |
| DeepSeek wf_r1 | pass, 1.2e-4 | 127 min | 36 min | round 1: five findings (one about a factor that cancels in the ratio, four about the note's wording); the fix step took 80 min; round 2: none |
| DeepSeek wf_r2 | pass, 8e-5 | 139 min | about 124 min (first loop ended at its 150-call budget with no answer, the second finished from its account) | 2 reviews, no finding |
| DeepSeek wf_r3 | pass, 3e-5 | 90 min | 69 min (the step evaluator then rejected the attempt: the note was written with a tool, not by the script; fixed in the prompt since) | 2 reviews, no finding |

For comparison on the same task: opencode 3/3 DeepSeek in 12-58 min and Kimi 1/2; the staged loop runs of the
same day 6/8 in 2-6 h; cmbagent's one-shot engineer 0/6 open-model cases on the b_y step (series 7567060).

Denario results stage (laptop, `~/cmb-runs/denario/rentals`, Denario's `Experiment` with every role on Kimi,
`engineer_mode="loop"`, `workflow="auto"`): the router chose `staged`; 5 of 5 steps fulfilled in about 85 min; the
review before the final researcher step had no finding; the Results section (20,000 characters, 8 figures) reports
the effects of the synthetic data within their stated intervals (rainfall rate ratio 0.939 for a true 0.942,
temperature optimum 24.3 C, 95 % interval 23.6-25.0, for a true 23.9; the year effect 1.19, interval 1.12-1.25, for
a true 1.16).

Changes made after these runs, from what they showed: the review step is capped at 60 tool calls and 30 minutes
and a note's wording is no longer a finding (DeepSeek wf_r1), and the router no longer reads a short report among
the task's own deliverables as a reason for `staged` (DeepSeek's choices on m04-1 and m07-1).

## The review after a fix

Each review round records the delivered files it read. The round after a fix is shown the previous round's
findings and the delivered files from before the fix, and checks that each confirmed finding changed the values by
the size and in the direction it implies, and that the changed lines apply the fix once.

Case `or_ds_r3` (the coordinator's OpenRouter run at 126a3c3): round 1 named the extra power of the mass in the
integrand; after the fix b_y went from 45 % high to 12-19 % low, and round 2, seeing only the new state, found
nothing. Replayed with the follow-up section (our DeepSeek, 2 samples; Kimi, 2 samples;
`~/cmb-runs/harness/replay_review_or_ds_r3.json`): 3 of 4 reviews raised one finding, the same one: the
wavenumber and spectrum conversions from the library's h-units are inverted (`k = kh / h`, `P = pk * h**3`),
with the evidence that the unrescaled normalisation printed 0.448 and the rescaling factor 3.24 where a native
computation in the transcript gave 0.807. That error was already in the step-1 script and is what remains after the
first fix. The control replay without the follow-up section (same models and samples,
`replay_review_or_ds_r3_nofollowup.json`) also gave 3 of 4: on this case the follow-up section did not change the
detection; the difference from the original round 2 is the reviewer (our quantised DeepSeek and Kimi against
OpenRouter's DeepSeek) and sampling. The section stays, since the over-correction it targets is still possible, but
its value is not demonstrated yet.
