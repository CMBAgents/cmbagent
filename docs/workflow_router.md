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
  - the loop transcripts and the step logs;
  - the small outputs;
  - the delivered files: the top level of the run directory and `data/`, without the caller's own files (below);
  - the accounts.
  How much of each the prompt holds is the subject of the next section.
- **Findings:** at most 6. They become one engineer step.
- **Limits:** at most `review_rounds` (2) reviews of `review_samples` (1) calls. A round with no finding ends the
  reviews.
- **After a fix:** the next round sees the previous findings and the delivered files from before the fix. It checks
  that the change has the size and direction each finding implies.
- **Model call:** the `reviewer` role. A registry entry's `thinking` fields for `reviewer`, or for `critic` when it
  names no `reviewer`, are sent with the request, so a reasoning budget given there keeps the answer inside the
  output limit. An entry with neither sends none, and the model's reasoning is then unbounded.
- **When the step that checks the findings fails:** the outputs from before it (copied to `logs/pre_review_K/`) are
  put back, its outcome is recorded as failed but non-blocking, and the run continues.
- **Records:** `logs/review_round_K.json`.

### What the review prompt shows

The reviewer can only check the code it is shown. In one run a review answered `ok` on a script whose error was on
a line the prompt had left out: the prompt cut every part to a share of its budget, the script in its middle, and
two files that repeated the task took the room of the missing lines. The prompt is now built code first.

**Budget.** A prompt holds at most `review_prompt_chars_small` characters (100,000), or
`review_prompt_chars_large` (240,000) when the review model's context window is at least 150,000 tokens. The
window is the registry entry's `context_tokens`, else `engineer_loop_context_tokens`: an entry that states no
window gets the small budget. Both settings are integers >= 20,000, the small one not above the large one;
`PlanContext` refuses anything else.

**Code.** These scripts are placed first and whole, with line numbers:
- `codebase/step_N.py` of every step, the script the executor ran or took over from the loop, in step order;
- every other script that one of them imports or names (`from tools import f`, `"codebase/called.py"`), and the
  scripts those use.

A script that no step ran is shown whole after them when there is room, and named when there is not. It is never
shown in part.

**Order in which the other parts give up space.** Each part starts at the size it would like. When the total is
above the budget, the parts are reduced in this order, each down to a floor before the next one is touched:

| Order | Part | Size it would like | Floor | Second floor |
|---|---|---|---|---|
| 1 | Input files (below) | 8,000 characters a file, 15% of the budget | nothing | nothing |
| 2 | Scripts no step ran | whole | nothing | nothing |
| 3 | Small output files | 3,000 a file, 20% | nothing | nothing |
| 4 | Loop transcripts | long commands and outputs clipped | nothing | nothing |
| 5 | Output of each step's final run | 6,000 a log, 20% | 4% | 1.5% |
| 6 | Task | whole | 20% | 8% |
| 7 | Previous round (after a fix) | findings whole, files 8,000 each, 25% | 8% | 4% |
| 8 | Delivered files | 8,000 a file, 30% | 8% | 3% |
| 9 | Accounts and reports | 6,000 a file, the 8 newest, 15% | 5% | 2% |

When every part is at its floor and the prompt is still too long, the same order is gone through again down to
the second floors. Only then is code cut.

- **Loop transcripts** are shortened in steps (commands and outputs clipped to 1,500 and 3,000 characters, then
  less); after the last step the end is kept and a line counts what comes before it.
- **Final-run output** keeps a quarter of its room for the beginning of a log and the rest for its end.
- **Task.** The instructions the caller gave with the task are kept. In the task itself the long passages (the
  text between two blank lines, above 1,200 characters) are shortened first, all to the same length, each keeping
  its beginning and a line that counts what it lost. When that is not enough, whole passages are left out of the
  middle, with one line that counts them: the statement at the start and the end of the task stay.
- **Files** of one part all get the same number of characters; a longer file is cut in its middle, with the cut
  marked. A file that would get less than 300 characters is left out and named.

**When the code does not fit.** Every script gets the same room and the shorter ones stay whole. A longer one
keeps its beginning and its end, and one run of lines between them is left out. The run starts and ends where a
function, a class or a block after a blank line begins when such a place uses at least half of the room, else
after a blank line, else at any line. The code section opens with the list of the lines that are not shown and
the functions and classes that begin in them, and the place of the cut names the range again:

```
[NOT ALL OF THE CODE IS SHOWN. Lines that are not shown:
- codebase/step_1.py: lines 208-317 of 397 (functions and classes that begin in them: integrate, normalise)
You have not read these lines: name under `not_seen` every range a check of yours needed.]
```

**Files of the caller.** A small text file at the top of the run directory or in `data/` is not read as
delivered when:

| The file | Where it goes |
|---|---|
| is named by `review_exclude_files` (names or globs, compared with the path relative to the run directory and with the file name; default empty) | not shown; listed as left out by the caller. The setting also keeps a small output file elsewhere in the run directory out of the prompt. It never hides a script. |
| holds the task text: all of it stands in the task as shown, in one piece and above 200 characters, or the task makes up 90% of it (whitespace is ignored in both comparisons) | not shown a second time; listed |
| was in the run directory before the first step ran and has the same size, modification time and content since | shown under INPUT FILES, first to give up space |

- The files present before the first step are recorded in `logs/files_before_first_step.json` when a review is
  on. The record is written once: a run started again in the same directory finds the first run's files there,
  and those are not inputs. A file the work writes again, even with the same content, is delivered.
- Without that record (a run directory of an earlier version, a review called on its own) only the comparison
  with the task text applies.
- A file that repeats the task and adds anything, a value or a line, is delivered.
- The step history (`logs/step_N_history.json`) is not used for this: with the loop engineer its baseline is
  taken after the loop has written files.

**What the reviewer is told.** After the instructions, the section WHAT THIS PROMPT SHOWS lists every part as
whole, cut or absent, with the files and the line ranges that are not shown. The instructions say that only what
is shown has been checked, and the findings block has a third key:

```json
{"verdict": "ok", "findings": [], "not_seen": ["codebase/step_1.py lines 208-317"]}
```

`not_seen` lists what the reviewer needed for a check and was not shown. It never changes the verdict.

**Partial review.** A review is partial when the prompt of the attempt that gave its verdict left out lines of
the code (`partial_code`), or when its `not_seen` is not empty. A round is partial when none of its reviews that
answered is a full one. An `ok` of a partial round is recorded as that:
- in `logs/review_round_K.json`: `review_partial`, `partial_code`, `omitted_code`, `not_seen`,
  `review_partial_note`;
- on the outcome of the reviewed step: `review_partial`, `review_partial_code`, `review_omitted_code`,
  `review_not_seen`, `review_partial_note`, and so in `logs/deep_research_run.json`;
- in `logs/analysis_status.json`, as `review_partial_steps` (written only when it is not empty; `status` is
  unchanged);
- in the graph state (`review_partial`) and on the round's entry in `logs/timing.json`.

A partial round with findings inserts the check step as usual and flags no outcome: the next round reviews the
changed work. A full review made later (after a resume) takes the flags off.

When code was cut, no further model call is made. The record's `whole_code` says what would show every line:
`needs_chars` (a budget that holds all of the code), `with` (the fallback model, when its budget is larger and
shows every line; the large budget likewise) and `note` (the same in words). When the fallback model answers
after the review model failed, its prompt is built for its own budget, and `partial_code` is read from that
prompt.

### A review without a usable reply

A reply is a failed review, not "no finding", when it is:
- empty;
- cut at the output limit. The limit is read from the reply's metadata: `finish_reason`, `stop_reason`,
  `stopReason` or `done_reason`, or the reason of a reply whose `status` is `incomplete`. A reply whose metadata
  gives no reason is not known to be cut;
- without a findings block that can be used (below).

**Reading a reply.** Every opening brace of the reply is tried as the start of a JSON object. The findings blocks
are the objects that name `verdict` or `findings`, fenced or not: an object the reviewer quotes from the instruction
or from a file counts like its own.

| The reply | Read as |
|---|---|
| One block, `{"verdict": "ok", "findings": []}` with or without a `not_seen` list, which ends the reply, with no braces before it that read like an object | `ok` |
| Every block holds at least one usable finding | `findings`: those of the last block |
| Anything else | a failed attempt |

- **What `ok` requires**, none of it depending on the keys a finding might be written with:
  - the ok block holds `verdict` and `findings`, each once, and beside them at most `not_seen`, once, a list of
    texts. Any other key could carry what the findings list should hold (a second list, a note, a count), and
    so could a `not_seen` that is a text, an object or a list with an object in it;
  - nothing but a closing fence follows the block, and no list stands around it;
  - no braces before the block read like an object (next item).
- **Braces before an ok block.** Braces are paired as written. They read like an object, and fail the attempt,
  when a sign stands between them: a quote (straight or typographic, single or double), a colon or an equals
  sign. A pair around such a pair reads like one too.
  - Failed: a second JSON object whatever its keys (a finding outside a block, findings under another key, the
    earlier findings with a status, the instruction's example), a Python dict, keys without quotes, typographic
    or escaped quotes, `key = value` in braces, a format field with its format (`{x:.3f}`).
  - Passed over: braces with no sign between them. A formula's arguments (`x^{p-1}`, `\frac{a}{b}`), a set of
    numbers (`{0, 0.5, 1}`), a placeholder (`{x}`), `{}`.
  - A brace without a partner fails the attempt when a sign stands on its open side (after an opening brace,
    before a closing one) within 200 characters of it or further on its line: a block that was cut, the end of
    one. Otherwise it is passed over.
- **Keys** are compared without regard to case: `Verdict`, `FINDINGS` and an entry's `Title` are read.
- **A key written twice:** the entries of every `findings` list of the block are read. Two different verdicts in
  one block fail the attempt.
- **Usable finding:** an object with a `title` and `evidence`. Other entries (text, an object without evidence) are
  malformed: the usable ones of the block are kept, and the record counts the others as `malformed_entries`.
- **Entries that ask for nothing:** an entry whose whole `action` is "no action", "none" or "nothing to do" is a
  check that passed and is left out.
- **`not_seen`:** at most 20 entries of at most 500 characters. An entry that names nothing ("none", "n/a", an
  empty text) is dropped. Beside findings the list is read whatever its shape: a text counts as a list of one.
- **Backslashes:** a block is read as JSON. It is read a second time, its strings taken as written, when a
  backslash in it starts no JSON escape (a formula, a path or a pattern whose backslashes were not doubled), or
  starts a backspace, a form feed or a carriage return before a letter. In that reading `\"` is a quote and every
  other backslash stays in the text with the character after it. A block in which every backslash starts another
  JSON escape is read as JSON says: a `\t` or `\n` before a letter cannot be told from a tab or a line break.
- **Failed, never `ok`:**
  - a block with the verdict `findings` and no usable finding;
  - a block with the verdict `ok` and a list that is not empty, or with no `findings` list;
  - a block that states no verdict and holds no usable finding, or two different verdicts;
  - a quoted `verdict` or `findings` key outside every block (a block that was cut or is not valid JSON);
  - blocks that disagree, one saying `ok` and another holding findings;
  - an `ok` block that holds a key besides its three, a `not_seen` that is not a list of texts, is followed by
    text, or comes after braces that read like an object;
  - more than 2000 opening braces that start no JSON object (the reply is not searched further).
- **Limits:** what the text before an ok block says in words is not read. Read as `ok`:
  - problems listed in prose, in a table or in a notation without braces (lines of key and value, tags) before
    an ok block. Parsing cannot decide this: an analysis that weighs a doubt and dismisses it reads the same,
    and a pattern for one phrasing (`verdict: findings` on a line) misses the next one (a line break, a count,
    another word) and fails a clean reply that matches it (`Verdict: findings: none`). The prompt asks for
    every problem that changes a result as a finding in the block;
  - a finding written in braces without any sign (`{title Inverted ratio}`);
  - a reply that ends at an ok object quoted in a sentence, which cannot be told from an answer.

One review makes up to three attempts and stops at the first reply that can be used:

| Attempt | Model | Request |
|---|---|---|
| `configured` | `review_model` (None: the engineer's) | The review prompt, with the role's reasoning budget. |
| `thinking_off` | the same | The registry's `no_thinking` fields in place of the role's budget, and an added instruction to reply with the findings block alone. Without `no_thinking` in the registry, only the instruction changes. |
| `fallback` | `review_fallback_model`; None: the engineer's model when it is not the review's | The review prompt, built for that model's budget; its attempt record holds `prompt` when the budget is another. |

- **Which attempts run.** After an unusable reply, all of them in order. After no reply in time, the same model is
  asked again only when the registry can turn its thinking off. After an error of the call, the next attempt is
  the fallback. Without a fallback model the review ends after the attempts of its own model.
- **Time.** Each attempt is given up after `review_call_timeout_s` (600 s; None or 0 removes the bound), so one
  review takes at most three times that. `PlanContext` refuses any other value that is not a finite number >= 0.
  - For a registry model, the request carries that timeout and the client does not resend it.
  - For other providers, the call is abandoned at the deadline and left to end by its client's own timeout.
- **Requests.** One per attempt, sent again inside the attempt after an error that may pass:
  - **Which errors:** a rate limit (429), a connection error, a timeout of the request, a 5xx. Any other error
    (authentication, bad request, an exhausted quota) ends the attempt at once.
  - **How often:** at most twice, so an attempt sends at most three requests.
  - **Pause:** 30 s. After a rate limit whose response carries `Retry-After`, that wait instead (at least 1 s). When
    it asks for more than 120 s the request is not sent again and the attempt fails.
  - **Time:** the resends run inside the attempt's `review_call_timeout_s`. None starts in the second half of that
    time.
  - **Record:** `requests` counts them, `resends` lists each resend, and `not_resent` says why a request that could
    have been sent again was not.
  - **Clients that resend by themselves.** A registry model's client is built for the attempt without resends of
    its own, and its repeat of an empty answer is not used, so the review's requests are all there are. Another
    provider's client, and a registry model's when the attempt has no time bound, resends on its own and those
    requests are not recorded: a rate limit or a connection error it gave up on is not sent again by the review, a
    timeout or a 5xx is.
- **No verdict.** When no review of a round gives a verdict, the round is recorded with the verdict `no_verdict`,
  no further review is made, and the run continues: a review never ends a run. The same holds when the review
  raises. The flag `review_unavailable` is then set:
  - on the outcome of the reviewed step, with `review_unavailable_reason`, and so in `logs/deep_research_run.json`;
  - in the graph state;
  - in `logs/analysis_status.json`, as `review_unavailable_steps` (written only when it is not empty; `status` is
    unchanged);
  - on the round's entry in `logs/timing.json`.
- **A verdict after no verdict.** When a resumed run makes the review due again and it then gives a verdict, the
  flag and its reason are taken off the outcomes and the state, the run and status records are written again, and
  the round's record keeps the earlier reason as `earlier_no_verdict`.
- **Secrets.** The text of an exception and of a reply goes through the same redaction as the prompt before it is
  written to a record, to a step outcome or to stderr.
- **Samples.** With `review_samples` above 1, the round has a verdict when at least one review answered;
  `reviews_failed` counts the others.

`logs/review_round_K.json` holds:

| Field | Content |
|---|---|
| `verdict` | `findings`, `ok` or `no_verdict` |
| `verdict_models` | the models whose replies gave the verdict |
| `reviews_failed`, `review_unavailable` | reviews without a verdict; true when none had one |
| `review_partial` | true when no review that answered was a full one |
| `partial_code`, `omitted_code` | true when no review that answered was shown all of the code; the lines left out (`path`, `lines` as `[first, last]` pairs, `of_lines`) |
| `not_seen` | what the reviews named as needed and not shown |
| `review_partial_note`, `whole_code` | the reason in words; when code was cut, what would show all of it |
| `delivered` | the delivered files as the review read them, without the caller's own files |
| `earlier_no_verdict` | only after a resume: the steps an earlier review of this run had flagged, with the reasons |
| `reviews[i].model`, `.verdict`, `.verdict_model`, `.attempts`, `.seconds`, `.malformed_entries`, `.error` | per review; `error` lists every failure when there is no verdict |
| `reviews[i].partial_code`, `.omitted_code`, `.whole_code`, `.not_seen`, `.partial` | per review with a verdict: how much it saw |
| `reviews[i].prompt` | `budget` (`small` or `large`), `budget_chars`, `context_tokens`, `chars`, `code_whole`, `omitted_code`, `whole_code_needs_chars` (when code was cut), `not_delivered` (`task_copies`, `inputs`, `excluded`) and `parts` |
| `reviews[i].prompt.parts.<part>` | `shown` and `omitted` in characters for `instructions`, `task`, `code`, `other_scripts`, `transcript`, `run_logs`, `outputs`, `reports`, `delivered`, `inputs` and, after a fix, `previous_round`; per file where the part is made of files (`path`, `chars`, `shown`; for code also `role`, `lines`, `omitted_lines`) |
| `reviews[i].attempt_records[j]` | `kind`, `model`, `seconds`, `requests`, `resends` (per resend: `after`, `error`, `at_s`, `pause_s`), `not_resent`, `reply_chars`, `finish_reason`, `output_tokens` and `reasoning_tokens` when the reply reports them, `thinking_off` (second attempt: whether the registry had fields for it), `malformed_entries`, `failure` (`empty_reply`, `cut_at_output_limit`, `no_findings_block`, `timeout`, `error`), `detail`, and the end of an unusable reply |

Registry fields the review reads, per model (`cmbagent_lg/llms.py`): `thinking.reviewer` or `thinking.critic`,
`no_thinking`, `timeout`, `context_tokens`. An endpoint whose entry gives none of the first three runs the review
with unbounded reasoning and cannot switch it off on the second attempt.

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
  - A loop step's script runs under the loop shell's policy in the executor too (`nodes._run_policy`): no secret
    variables, the step's scratch `HOME`, the interpreter first on `PATH`, the credential sandbox on macOS. The loop
    checked the script under that policy, so the executor's run is the same run, and the loop's final run can stand
    for it. A script that needs a secret variable or the user's home fails in the loop, where the model sees it,
    rather than passing there on a fallback and behaving otherwise in the executor. One-shot steps keep the
    engine's environment.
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
  - The shell runs exactly that command as the executor does: the engine's interpreter, the same environment
    policy, stdout and stderr apart. It keeps the shell's default timeout unless the model asks for more; a run
    stopped before the step's execution timeout does not count as the final run. The prompt says both.
  - When the model replies without a tool call and that run is missing or out of date, the loop runs the script
    itself with the execution timeout and shows the model the output. It does not start the run when less wall
    budget is left than an earlier run of this loop took.
  - After a failed run that is still current, the model is sent back once with a note. The same reply again ends
    the loop: it is the model's account of why the step cannot be done.
  - At most three such turns per loop (`_MAX_FINAL_RUN_TURNS`).
  - The stop rule accepts the loop's own successful run when no change can be shown, even where the run directory
    is too large to compare whole. Only the executor's reuse is refused then, so such a step is not run again and
    again inside the loop.
- **Record.** `logs/step_N_final_run.json` (`self_debug/final_run.py`) holds:
  - the script's sha256 (line endings normalised) and those of every other file under `codebase/`, scratch
    directories, bytecode and run logs excepted;
  - the interpreter, a digest of the environment, exit code, timeout and wall time;
  - stdout and stderr, kept whole beside the loop's shell outputs, with their sha256;
  - the run directory as the manifest walk sees it before and after the run, and a digest of every file of the run
    directory, which also covers what the walk skips (hidden files, tracker and cache directories, directories over
    its per-directory limit). Desktop and version-tool metadata (`.DS_Store`, `._*`, `.git/`) is left out, so a
    file browser opening the directory does not make a finished run look changed;
  - the state of `codebase/` as the run left it, so a file the script itself writes there is part of its result.
    A symlink there is hashed by its target's content. A pipe, socket, device or symlinked directory, there or in
    the run directory, is never opened (a read could block) and makes the reuse impossible;
  - the files the run wrote, with their sha256 (by size and time above 256 MB).

  Files the script reads are not recorded: telling them apart would need an audit hook in the interpreter, and the
  run would no longer be the engine's.
- **Reuse.** The executor takes the record as its run, and logs `REUSED the loop's final run`, when all of these
  hold:
  - `loop_trust_final_run` is on (the default);
  - the record and its stream files carry the digests the loop returned to the engine in graph state (`logs/` is
    writable by the model, so the files are never trusted alone);
  - the run exited 0 without a timeout, with the engine's interpreter and the environment the executor would give
    the script;
  - the script it is given has the recorded hash, no file under `codebase/` changed, and no file there names the
    scratch directory (whose files are not compared);
  - the run directory is exactly as the run left it (size, mtime, ctime and inode of every file, the files the walk
    skips included), and it could be compared whole: no walk cap hit, no directory over the per-directory limit, no
    symlinked directory other than a top-level `data`.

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
- **Size.** The larger of two numbers in the same units:
  - the estimated conversation (3 characters a token);
  - the reported prompt of the latest call made since the last compaction (`input_tokens`, without its output),
    plus the estimate of what was added after it scaled by the ratio that call showed, less the system prompt.

  Printed numbers can tokenize at 1-2 characters a token, and without the reported size such a conversation
  overflowed the window under the estimated trigger. Usage reported before a compaction is never read again, which
  is what keeps the re-firing away.
- **Thresholds.** Compaction triggers at 85 % of the room the window leaves the conversation; the output limit is
  the loop's setting or, when unset, the model's own.
- **How far it shrinks.** It keeps 30 % of the trigger verbatim, divided by the observed ratio, and asks the summary
  to stay under, and cuts it at, 15 %. Tool results in the kept part are cut to their head and tail when the kept
  part is still over 1.25 times its share; each cut result names the file that holds it whole. One tool result is
  kept inline up to half of what compaction keeps, or 15 % of the trigger if more (4-50 KB; the prompt states the
  number), the whole of it in a saved file. `read` sizes its pages in bytes to that limit, so a page is never cut
  again and its header and continuation offset are always true. A compaction ends near half the trigger.
- **Spacing.** It never runs on two calls in a row, unless the conversation would not fit the next call.
- **Failed summary.** A failed summary call is not retried for four calls. Below the window's limit the
  conversation is kept as it is. At or above it, the summary is tried once more; if that fails too, the oldest
  turns are dropped (calls kept with their results) with a note naming the transcript and the saved outputs, so
  the next call fits.
- **Accounting.** The summary call's tokens count in the token budget, and its time (failed calls included) in the
  loop's model time.
  - Both reach `logs/timing.json` (`compactions`, `compactions_failed`, `history_dropped`, `compaction_s`,
    `compaction_tokens` per loop).
  - The transcript records each compaction, failure and drop when it happens, with the size before and after.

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
over calls, so parallel calls overlap.

The router and the planner run before the run directory is known. Their time is held under the run's context object
(the one passed to both planning and execution; two equal contexts are two runs) and written when that run starts
executing, so it reaches the file only when planning and execution run in one process,
and never another run's file. A default run writes no such file.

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
