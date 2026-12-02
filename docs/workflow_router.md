# Workflow router, independent review and carried state

## Opting in

The workflow layer is off by default. A context built as before (`engineer_mode="one_shot"`, no `workflow`) runs
the planner and the steps exactly as before:
- no router call;
- no review;
- no new planner or replanner text;
- no plan-number note;
- no `logs/workflow.json`.

A caller turns the layer on (`workflow.layer_on`) in either of two ways:
- by naming a workflow: `workflow="auto"`, `"single"`, `"staged"` or `"open"`;
- with `engineer_mode="loop"`, which means `staged`, with no router call.

`final_review` left at None follows the layer; True or False forces it.

## What the layer does

| Part | Where | What it does |
|---|---|---|
| Router | `cmbagent_lg/workflow/router.py`, first node of the planning graph | With `workflow="auto"`, it reads the task, the caller's planner instructions, the agents and the top level of the input roots, and chooses `single`, `staged` or `open` with two to four reasons. `workflow_hint` informs it. Any failure of the call falls back to `staged`. The choice rides on the plan (`Plan.workflow`, `Plan.workflow_reasons`) and is written to `logs/workflow.json`. |
| `single` | router | No planner. One engineer step does the whole task, run by the loop engineer. When a report agent is available and the caller's instructions ask for a written report or a results section, a final report step follows it, so a caller that wants a report never receives the engineer's code and output as one. |
| `staged` | planner + `deep_research` | Each step's loop starts from the previous steps' accounts. |
| `open` | as `staged` | Longer loop budgets, for open-ended analyses. |
| Budgets | `cmbagent_lg/workflow/budgets.py` | A floor on the `engineer_loop_*` settings per workflow: `single` 150 calls, 90 min and 12M tokens per attempt; `open` 120 calls, 60 min and 9M tokens. The step that checks a review's findings is capped at 60 calls and 30 min. The attempts of one step share `engineer_loop_step_factor` (3) times one attempt's wall time and tokens. |
| Independent review | `cmbagent_lg/workflow/review.py`, node `independent_review` after `run_step` | See the review section below. |
| Carried state | `self_debug/nodes._previous_step_accounts` | Every loop ends with an account: its final message, or a wrap-up call without tools when a budget ended it. The next step's loop gets the latest account of each earlier step. A fresh run moves the loop and review logs of an earlier run in the same directory to `logs/earlier_run_<time>/`. |
| Numbers in plans | planner and replanner prompts; `planning/plan_numbers.py` | When the layer is on, the planner and replanner are told to name a number's source instead of writing it from memory. A step with three or more numbers the task does not state gets a bullet saying they are unverified. |

### The independent review

- **When:** after the last engineer step is fulfilled, before any final report step.
- **What it reads:**
  - the task, with the caller's instructions;
  - the scripts, with line numbers;
  - the loop transcripts or the step logs;
  - the small outputs;
  - the delivered files: the top level of the run directory and `data/`;
  - the accounts.
- **Findings:** at most 6. They become one engineer step.
- **Limits:** at most `review_rounds` (2) reviews of `review_samples` (1) calls. A round with no finding ends the
  reviews.
- **After a fix:** the next round sees the previous findings and the delivered files from before the fix. It checks
  that the change has the size and direction each finding implies.
- **When it fails:**
  - A review that fails for any reason is skipped.
  - When the step that checks the findings fails, the outputs from before it (copied to `logs/pre_review_K/`) are
    put back, its outcome is recorded as failed but non-blocking, and the run continues.
- **Records:** `logs/review_round_K.json`.

### Safety of the loop engineer

- **Remote execution.** The loop is refused under `CMBAGENT_LG_REMOTE_EXECUTOR`, and the one-shot engineer writes
  that step instead: its shell would otherwise run on the engine host while the executor uses the guest.
- **What is guarded:**
  - **Environment.** The shell does not get variables named like secrets (`*_API_KEY`, `*_KEY`, `*_TOKEN`,
    `*_SECRET`, `*PASSWORD`, `*CREDENTIALS`), the endpoint registry variable, or the SSH agent socket.
  - **Home.** Its `HOME` is a scratch directory under the step's loop logs. `~`, however a command spells it, reaches
    no credential, and the user's own site-packages stay importable.
  - **Files.** `read`, `write`, `edit`, `grep` and `glob` refuse the credential directories (`~/.ssh`,
    `~/.config/llm`, `~/.aws`, `~/.gnupg`, gcloud and docker configuration) and the registry with its key files.
    Outside the run directory they also refuse files named like credentials (`.env`, `*.env`, `env.sh`, `.netrc`,
    `*.key`, `id_*` keys).
  - **Commands.** A command that names one of these paths in its text is refused.
  - **macOS sandbox.** On macOS, when `sandbox-exec` works (not inside another sandbox), every shell command runs
    under a profile that denies reading and writing the credential directories and key files, however the path is
    built (for instance from strings joined inside a script).
  - **Redaction.** The values of secret variables and of the registry's keys are redacted from tool results,
    transcripts, accounts and review prompts.
- **What is not guarded:**
  - On Linux, or inside another sandbox, there is no file-system sandbox: a command that builds an absolute path to
    a key file at run time can read it.
  - The executor runs the step's script with the engine's full environment. When it takes the loop's final run
    instead (see below), that run had the loop shell's environment: no secret variables, a scratch `HOME`.
  - Network access and process signals are not restricted.
  - For untrusted tasks, run the whole engine under a sandbox (sandbox-exec, bwrap or a container) that has no
    access to credentials.
- **Outputs.** Files the loop wrote that the step's run (the executor's, or the loop's final run it took) did not
  write are listed in the step's manifest as `written_by_loop`, so the evaluator, later steps and a caller's harvest
  see them.
- **Budgets.** A step whose loops used up `engineer_loop_step_factor` times one attempt's budget ends as exhausted
  (the adaptive replanner may rewrite it), not as a model failure. An error in the loop's own code fails the
  attempt as an internal error, with its traceback logged. Only model and transport errors count as model
  failures.
- **Review.**
  - A failed review-check step leaves nothing of its own: the covered outputs (top-level files, `data/`, the step
    scripts) are made equal to the backup, files it created are removed, and its manifest and summary are emptied.
  - When the outputs are too large to back up (over 200 MB), the findings are recorded and not applied.

### The final run

A benchmark pilot of 12 cases showed the loop close to opencode in accuracy but 3-10 times slower. In one case the
loop finished, the executor ran the whole script again (1,404 s) and it crashed at its last line while writing the
answer (a `%` in a notes string read as a format specifier). The step failed, a new 77-minute loop delivered the same
fault, and the executor ran 1,234 s again to the same crash. An error in the script must surface inside the loop,
where one edit fixes it, and a verified run must not be repeated.

- **Stop rule.** A loop step is done only after its final run: `python codebase/step_N.py` from the run directory,
  with no arguments, to the end with exit code 0, and nothing changed since.
  - The shell runs exactly that command as the executor does: the engine's interpreter, stdout and stderr apart,
    the step's execution timeout unless the model asks for less.
  - When the model replies without a tool call and that run is missing or out of date, the loop runs the script
    itself and shows the model the output. The run is bounded by the remaining wall budget and the execution
    timeout.
  - After a failed run that is still current, the model is sent back with a note.
  - At most three such turns per loop (`_MAX_FINAL_RUN_TURNS`).
- **Record.** `logs/step_N_final_run.json` (`self_debug/final_run.py`) holds:
  - the script's sha256 and those of the other top-level scripts of `codebase/`;
  - the interpreter, exit code, timeout and wall time;
  - the paths of stdout and stderr, kept whole beside the loop's shell outputs;
  - the run directory as the manifest walk sees it before and after the run;
  - the files the run wrote, with their sha256 (by size and time above 256 MB).

  Files the script reads are not recorded: telling them apart would need an audit hook in the interpreter, and the
  run would no longer be the engine's.
- **Reuse.** The executor takes the record as its run, and logs `REUSED the loop's final run`, when all of these
  hold:
  - `loop_trust_final_run` is on (the default);
  - the run exited 0 without a timeout, with the engine's interpreter;
  - the script it is given has the recorded hash, and no other top-level script of `codebase/` changed;
  - the run directory is exactly as the run left it (size, mtime, ctime and inode of every file), and both walks
    were complete.

  Otherwise it runs the script and logs why it did not reuse the record. `loop_trust_final_run=False` always runs
  it, and the loop's prompt then says so.
- **What downstream reads.** The manifest is built from the recorded walks by the same `attempt_manifest.build`.
  `step_N.log`, `logs/step_N_data_manifest.json` and the step history (a clean write) are written as after a run.
  So `output_postcondition`, both evaluators, later steps and the review read what a rerun would give them.
  - The one difference: a file the final run created is listed as `new` rather than `modified`, which is what it
    is.
- **Not covered.** A file outside the run directory that changes between the loop's end and the executor.

### Compaction

The same pilot's time breakdown showed compaction on 1,134 of the 1,335 loop calls. Each compaction added 33-88 s
against about 4 s for a turn without one, an estimated 55 % of all wall time, while the prompts averaged only
33-36k tokens.

**Cause.** LangChain's `SummarizationMiddleware` compacts when either of two sizes reaches the trigger:
- the estimated conversation;
- the `total_tokens` the provider reported for the last call.

The trigger was computed for the conversation alone, with the system prompt subtracted. The reported number also
counts the system prompt and the call's own output, thinking included. So after one compaction, the next call
still reported more than the trigger (system prompt + summary + kept third + output) and compaction ran again,
turn after turn. `tests/test_loop_compaction.py` reproduces it: 20 turns of 2k tokens under a 29k trigger, each
call reporting 36k (14k system prompt, 6k output). The base middleware compacted on 15 of the 22 calls; the loop
now compacts once.

The transcript also recorded each compaction one call late: the record was written by the budget middleware,
which runs before the summarization middleware.

**Fix** (`loop_engineer._compaction_middleware`, `compaction_sizes`):
- Only the estimated conversation size triggers compaction, at 85 % of the room the window leaves it.
- It keeps 30 % of the trigger verbatim and cuts the summary at 15 %, so a compaction ends near half the trigger.
- It never runs on two calls in a row, unless the conversation would not fit the next call.
- The summary call's tokens count in the token budget, and its time in the loop's model time.
- Both reach `logs/timing.json` (`compactions`, `compaction_s`, `compaction_tokens` per loop).
- The transcript records each compaction when it happens, with its size before and after.
- A failed summary call leaves the conversation as it is, instead of replacing it with the error text.

**Half-budget reminder.** In three pilot cases the first 90-minute loop ended on its wall budget without any script.
A loop that reaches half its wall time, tool calls or tokens without the step's script is now told once to write
and run it, and to refine it afterwards.

### Timing record

With the layer on, `logs/timing.json` (`workflow/run_timing.py`) is rewritten after every timed phase, cumulative
over the run:
- **Phases.** Router, planning, engineer (the loop), checks (pre-flights and `output_postcondition`), executor
  (with how many runs were reused and their script time), evaluators, replanning and review. The total is their sum.
- **Per step.**
  - The step's wall time and its own phases.
  - Each loop: wall, model and tool time, the time of the final runs the loop made itself, calls, stop reason and
    final-run state.
  - Each executor pass: total and script time, reused or not.
- **Review rounds.** One entry per round, with its time.

Model time counts every model call of the loop: compaction and the closing account included. Tool time is summed
over calls, so parallel calls overlap. The router and the planner run before the run directory is known: their
time reaches the file only when planning and execution run in one process. A default run writes no such file.

## Workflow types

Three types, defined by what the task asks for rather than its subject:

- **single**: one computation, or a few tightly linked ones, whose deliverables are named in advance and which one
  engineer with tools can do in one session. A benchmark task with a fixed answer file is this. Splitting such a
  task made each step rediscover the context: each step's loop spent its first 10-20 calls re-reading the task and
  re-probing the same packages, and a 12-58 min single session became 2-6 h of staged loops.
- **staged**: dependent stages with intermediate artefacts that each need a session, several heavy products, or a
  separate written report required by the caller. A paper pipeline's results stage with a fixed method is this.
- **open**: an open-ended analysis written up at the end. It differs from staged only in its budgets.

## Router choices, 1 December 2026

No hint, `workflow="auto"`.

| Input | Kimi K3.1 Pro | DeepSeek v4.1 flash |
|---|---|---|
| 11 benchmark task texts (one answer file each) | single on 9 to 10 of 11, depending on the call | single on 9 to 11 |
| The task with two independent heavy computations | staged in both calls | single |
| Paper-pipeline results stage, three example projects | staged, staged, open | staged on all three |

Where the two models disagree, both readings are defensible. A caller who knows its tasks are single sessions can
say so with `workflow_hint` or fix `workflow`.

## Budgets: the evidence

| Observation (laptop, 1 December) | Consequence |
|---|---|
| opencode on one benchmark sub-task, one session: 23-60 tool calls, 12-58 min | `single`: 150 calls, 90 min per attempt, about twice opencode's longest |
| Staged loops with 4-5 cases on two DeepSeek servers: 35-170 s per model call; most 45-min loops ended by the wall budget | Under load the wall budget binds. The staged per-step budget was not raised: at 15-20 s per call, 45 min is 130-180 calls, beyond the tool budget. |
| Kimi loops: 7-56 s per call, but up to 40 min of a loop spent in its own accuracy runs | Kimi spends its wall time in tools; the habits section asks for checks in proportion to the budget. |
| A single-session fix step with the full single budget took 80 min and 125 calls on five findings, four of them about the wording of a note | The fix step is capped at 60 calls and 30 min, and a note's wording is a finding only when the task asks for that statement. |

## Laptop results, 1 December 2026

Single-session runs on one benchmark sub-task (four values, tolerance 0.4 %), `workflow="auto"`, one DeepSeek case
per server. The router chose `single` in every run.

| Run | Answer (max rel. error) | Wall | First correct answer on disk | Review |
|---|---|---|---|---|
| Kimi 1 | pass, 7e-5 | 15 min | 9 min | no finding |
| Kimi 2 | pass, 6e-5 | 21 min | 14 min (its first value was 70 % high; the loop found the error itself) | no finding |
| DeepSeek 1 | pass, 1.2e-4 | 127 min | 36 min | round 1: five findings, none about a delivered value; the fix step took 80 min (now capped); round 2: none |
| DeepSeek 2 | pass, 8e-5 | 139 min | about 124 min (the first loop ended at its 150-call budget, the second finished from its account) | no finding |
| DeepSeek 3 | pass, 3e-5 | 90 min | 69 min (the attempt was rejected because a note was written with a tool, not by the script; the prompt now asks the script to write every deliverable) | no finding |

For comparison on the same sub-task:

| Engineer | Result | Time |
|---|---|---|
| Single-session runs above | 5/5 | Kimi 15-21 min, DeepSeek 90-139 min |
| opencode, DeepSeek | 3/3 | 12-58 min |
| opencode, Kimi | 1/2 | 9-12 min |
| Staged loop runs of the same day | 6/8 | 2-6 h |
| cmbagent's one-shot engineer (earlier series) | 0/6 open-model cases on that step | — |

On a provider with full-precision DeepSeek the same code took 15 and 33 min. The DeepSeek wall time here is the
laptop's shared servers.

Paper-pipeline results stage: Denario's `Experiment`, every role on Kimi, `engineer_mode="loop"`, `workflow="auto"`,
run on a synthetic count-regression project.
- The router chose `staged`. 5 of 5 steps were fulfilled in about 85 min, and the review had no finding.
- The Results section reports the synthetic effects within their stated intervals.

## The review after a fix

One provider run went wrong in two stages:
1. Round 1 named the extra power of a variable in an integrand.
2. After the fix, the values went from 45 % high to 12-19 % low, and round 2, seeing only the new state, found
   nothing.

Replayed with the follow-up section (2 DeepSeek and 2 Kimi samples), 3 of 4 reviews raised the same finding: a unit
conversion of the library's output inverted. The evidence was the unrescaled normalisation, 0.448 against 0.807
computed natively in the transcript. That error predates the first fix and is what remained after it.

A control replay without the section also gave 3 of 4. So on this case the section did not change the detection; the
difference from the original round 2 is the reviewer (our models against the provider's) and sampling. The section
stays, since the over-correction it targets is still possible, but its value is not demonstrated yet.
