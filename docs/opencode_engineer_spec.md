# What opencode's agent loop does, and what the loop engineer takes from it

Source: opencode (MIT licence, Copyright (c) 2025 opencode), github.com/sst/opencode at commit 5bd404bb, the build the
data benchmark ran (`opencode run --standalone --auto`, Code Mode on, no project instructions, no MCP, no plugins).
Paths below are relative to `packages/core/src/` of that tree. The traces cited are eight laptop runs of one
benchmark sub-task (a numerical computation of four values from a library's output and two published fits; six
DeepSeek v4.1 flash, two Kimi K3.1 Pro).

## Ingredients

| Ingredient | What it does | Where |
|---|---|---|
| Session loop | One model call per step; every tool call of the reply is executed and its result appended; the loop goes on until a reply has no tool call. The build agent has no step limit (`agent.steps` unset); when one is set, the last step gets `MAX_STEPS_PROMPT` and `toolChoice: "none"`, so the model must answer in text. | `session/runner/llm.ts:255-300`, `session/runner/max-steps.ts` |
| Output limit | A reply that stops at the output limit (finish `length`) is followed by a synthetic message: "Your last response hit the output token limit ... Break the remaining work into smaller pieces." The step fails after two such continuations in a row. | `session/runner/llm.ts:43-44, 370-386` |
| System prompt | For model ids without an override (DeepSeek, Kimi), only the baseline: a harness preamble, "Prefer parallelizing independent tool calls", tool guidance (prefer dedicated tools over the shell; write creates or replaces, edit for targeted changes; `oldString` must occur exactly once or `replaceAll`), "Keep changes consistent with ... the surrounding code", "Treat unfamiliar files ... as potential user work". Nothing about verification, library source or scientific care. GPT and other families get longer overrides (`gpt.txt`: "Verify the correctness of your solution through execution ...", "Evidence before synthesis", "final numeric or rendered results should come from executed code, not copied text plus mental math"). | `session/runner/prompt/system.txt`, `session/system-prompt.ts`, `plugin/optimize.ts`, `plugin/system-prompt/gpt.txt` |
| Code Mode | The model gets one `execute` tool taking a JavaScript program that calls `tools.shell`, `tools.read`, `tools.write`, `tools.edit`, ... and returns a value; the catalogue of those inner tools is listed in the instructions. | `codemode/instructions.ts`, `codemode/tool.ts` |
| shell | `command`, `workdir`, `timeout` (default 2 min, 10 min in Code Mode). Combined stdout and stderr; the exit code is appended when non-zero; on timeout a foreground command is moved to the background, not killed, and the session is notified when it ends. | `tool/plugin/shell.ts:27-60`, `shell/result.ts` |
| Output truncation | Shell: the last 50 KiB / 2000 lines, `[showing lines a-b of n; full output saved to <file>]`. Other tools: the first 2000 lines / 50 KiB with the same note. The full text stays in a file the model can read or grep. | `shell.ts:900-957`, `tool-output.ts:13-150` |
| read | `path`, `offset` (1-based), `limit` (at most 2000 lines or 50 KB per page); each line as `<n>: <text>`, a footer with the offset to continue; directories listed one entry per line. | `tool/plugin/read.ts:28-48, 376-431`, `tool/read-filesystem.ts` |
| edit | `oldString` → `newString`; exact match, then retried ignoring typographic quote/dash/space variants and trailing whitespace; zero matches fail; several matches fail unless `replaceAll` ("Found N matches ... expected exactly one. Add more surrounding context"). | `tool/plugin/edit.ts:20-30, 270-350` |
| write, grep, glob | Create or replace a file; ripgrep over a path with an optional file glob; files matching a glob. | `tool/plugin/write.ts`, `grep.ts`, `glob.ts` |
| Compaction | When the prompt nears the window (reserve max(16000, 15 % of the window) free), older history is replaced by a structured summary (Objective, Requirements, Decisions, Work State, Next Move, Relevant Files, Important Context) and the last ~15000 tokens are kept verbatim. With a 65536-token window it fires near 49500 tokens. | `session/compaction.ts:125-260` |
| Retry | Model calls: exponential backoff from 2 s capped at 10 s per gap, 10 retries, retry-after honoured up to 15 min, at most 3 retries of timed-out attempts. The benchmark set the request timeout to 30 min. | `model-retry.ts:11-90`, `session/runner/retry.ts` |
| Doom loop | Not implemented in 5bd404bb: `doom_loop` survives only as a legacy permission key (the benchmark set it to allow). | `v1/config/permission.ts:27` |
| Background processes | Background shells are session jobs; `opencode run` does not exit while one runs (`background_wait`). In the dry run d1 it waited 34 min for a convergence check the model had backgrounded. | `session/background.ts`, `packages/cli/src/run/noninteractive.ts:475` |
| Limits from the harness | DeepSeek: context 65536, output 16000, no reasoning budget in the request (thinking counts against the 16000); Kimi: context 200000, output 32000, reasoning effort high. | the benchmark's opencode harness |

## What the traces show

| Run | Calls | Shell / read / write / edit (inner) | Calls reading installed source or signatures | Largest output of one call (tokens) | Largest prompt |
|---|---|---|---|---|---|
| DeepSeek r4 (pass) | 40 | 37 / 4 / 2 / 1 | 12 | 7938 | 47949 |
| DeepSeek r5 (pass) | 60 | 55 / 3 / 5 / 0 | 24 | 8523 | 47351 |
| DeepSeek r6 (pass) | 55 | 49 / 2 / 4 / 2 | 22 | 5025 | 58767 |
| DeepSeek r1-r3 (server stall) | 23-35 | mostly shell | 13-17 | 7518 | 54769 |
| Kimi r1 (pass) | 33 | 25 / 6 / 5 / 9 | 6 | 2742 | 39332 |
| Kimi r2 (wrong) | 19 | 13 / 1 / 3 / 5 | 4 | 2551 | 24374 |

The pattern of a passing DeepSeek run (r4): read the task; check versions; list the installed package, read the part
of its source holding the published table (`grep -n ... -A 120`); probe the parameter object's attributes; call the
library, read the `TypeError`, print `inspect.signature` and `inspect.getsource` of the function, call again (five such
round trips, each a few seconds); write the script once (8 KB) and run it in the same `execute`; compare against
the installed package's own implementation; fix the integrand with one `edit`; rerun. Each error costs one model call
of a few hundred tokens and seconds of compute. In cmbagent's one-shot engineer the same errors each cost a whole
script (600-1500 lines, some cut at the output limit), an evaluator call and one of six attempts.

## Which ingredients plausibly mattered

| Ingredient | Verdict | Why |
|---|---|---|
| Tool loop with immediate feedback | mattered | Every passing run made 25-60 calls, most of them short probes; API errors were fixed in one call each. |
| Shell with library-source reading | mattered | Every run that answered read the published coefficients from the installed source; 12-24 introspection calls per DeepSeek run. The one-shot engineer recalled them (wrong) or left them at zero. |
| Edit instead of rewrite | minor | DeepSeek used `edit` 0-3 times; it rewrote whole probe scripts through the shell. The gain is the size of each iteration, not the edit tool. |
| System prompt | small | The baseline prompt says nothing about verification or sources; the behaviour came from the model and the loop. Kimi's wrong answers were confident and unverified, which a stronger prompt and an independent review address (`bench/review_phase.py`). |
| Code Mode (`execute`) | not needed | 0-9 of 19-60 calls combined two inner tools (write then run); plain parallel tool calls give the same. |
| Truncation with the full output on disk | helpful | Keeps library listings and long tracebacks from filling a 65536-token slot. |
| Compaction | needed for long DeepSeek runs | Prompts reached 47-59k tokens on a 65536 slot. |
| Uncapped thinking (16000 output) | unclear, probably small | Only one of 242 DeepSeek calls produced more than 8000 output tokens (thinking included); cmbagent caps reasoning at 8000 per call. The loop makes the cap a setting so it can be measured. |
| Retries and 30-min request timeout | mattered for availability | With the 5-min default, queued DeepSeek requests timed out, were resent and stalled the server (r1-r3). |
| Background jobs kept alive | harmful | `opencode run` waited 34 min for a backgrounded check. |
| Doom-loop detection | absent | Not in this build. |

## What the loop engineer implements (`cmbagent_lg/self_debug/loop_engineer.py`)

- `PlanContext.engineer_mode = "loop"` (default `"one_shot"`): the step's engineer is LangChain's `create_agent` with
  six plain tools, `shell`, `read`, `write`, `edit`, `grep`, `glob`, in the run directory; the one-shot engineer
  stays the default.
- shell: `bash -c` with cwd the run directory and the engine's Python first on PATH; timeout per call (default the
  smaller of 300 s and the step's execution timeout, at most the step's execution timeout); the process group is
  killed on timeout; output head and tail with a note and the full text in `logs/`; process groups still alive
  (background jobs) are killed when the loop ends.
- read with line numbers and ranges; edit with an exact, unique match (several matches fail unless `replace_all`);
  write; grep and glob in Python (no external binary).
- System prompt (`self_debug/templates/loop_engineer.yaml`): opencode's working habits as stated in its prompts and
  observed in the passing runs (inspect an installed library's signature or source before using it, take published
  coefficients from an installed implementation, run small probes first, repair by editing, run and check before
  declaring done, every delivered number written by the code that computed it), domain-neutral, plus the step
  context the one-shot engineer gets.
- Stop: a reply with no tool call ends the loop, with one reminder if the step's script does not exist. It ends
  only once the script has had a final run, the engine's own command, to exit code 0 with nothing changed since.
  Without one, the loop runs the script itself and shows the model the result, so a failure is fixed inside the
  loop (`docs/workflow_router.md`, "The final run"). Budgets on tool calls, wall time and tokens end it too.
- Output limit: a reply cut at the output limit gets opencode's continuation note, at most three times.
- Compaction: LangChain's `SummarizationMiddleware` with opencode's summary template, and the loop's own rule for
  when and how far it compacts (`_compaction_middleware`, `compaction_sizes`; `docs/workflow_router.md`,
  "Compaction").
  - It runs when the conversation reaches 85 % of the room the window leaves it, or `engineer_loop_compact_at_tokens`
    less the system prompt if lower. The size is the estimate, or the provider-reported prompt of the latest call
    since the last compaction plus what was added, compared like with like.
  - It ends near half the trigger: 30 % kept, the summary under 15 %, one tool result kept inline up to half of
    what is kept.
  - It never runs on two calls in a row unless the next call would not fit. A failed summary drops the oldest turns
    when the conversation no longer fits.
  - Its time and tokens count in the loop's budgets.
  - The summary call has three settings, each `None` by default (the loop's own client, its output limit, and
    15 % of the trigger, as before): `engineer_loop_summary_model` (the model of that call only),
    `engineer_loop_summary_max_output_tokens` (its output limit) and `engineer_loop_summary_cap_tokens` (an upper
    bound on its size). A summary model whose request fails is replaced for that summary by the loop's client.
    `docs/workflow_router.md`, "The summary call's settings".
- A loop that reaches half its wall time, tool calls or tokens without the step's script is told once to write and
  run it now.
- Repeated identical tool calls (three in a row) return a note instead of running again; four such refusals in a
  row end the loop (laptop runs: Kimi K3.1 Pro repeated one call 35 times in a row, never reading the note).
- A loop ended by a budget gets one more call without tools for an account of what was established and what
  remains (opencode's `MAX_STEPS_PROMPT`), saved as `logs/step_N_loop_attempt_K_report.md` and given to the next
  attempt with the path of its probe scripts; without it a 45-minute loop that wrote no script left nothing to the
  next.
- Reasoning budget: `engineer_loop_reasoning_budget` (None: the registry's coder setting; 0: no budget; N: N tokens).
- The loop leaves `codebase/step_N.py`. The executor takes the loop's recorded final run when the script and the
  run directory are as that run left them (`loop_trust_final_run`), and runs the script otherwise. Everything after
  (static and API pre-flights, `output_postcondition`, the two evaluators, the replanner) is unchanged and reads what
  it reads now: the script, its printed output and the files it wrote. The transcript is kept in
  `logs/step_N_loop_attempt_K.jsonl` (model replies, tool calls and outputs, compactions, final runs, the stop
  reason).
