"""The loop engineer (`PlanContext.engineer_mode = "loop"`): one attempt of a step is a tool-calling loop.

The one-shot engineer writes a whole script per attempt, and every error costs an execution, an evaluator call and
one of the step's attempts. Here the model works in the run directory with six tools (`shell`, `read`, `write`,
`edit`, `grep`, `glob`): it probes the installed packages, runs code, sees the error at once, edits the line at
fault and runs again, and leaves the step's script at `codebase/step_N.py`. The engineer node then hands that script
to `format_engineer` as if the one-shot engineer had written it, and everything after (static and API pre-flights,
the executor, `output_postcondition`, both evaluators, the replanner) is unchanged.

The step is done only after a final run: the script run as the engine runs it (`python codebase/step_N.py` from the
run directory, no arguments) to the end with exit code 0, recorded by `final_run.py`. When the model stops without
one that is still current, the loop runs the script itself and shows the model the result, so an error in the
script's last lines is fixed here with one edit rather than found by the executor after a full run. The executor
takes a recorded successful run as its own when nothing it depends on changed since (`final_run.reusable`).

Adapted from opencode (MIT License, Copyright (c) 2025 opencode; github.com/sst/opencode at 5bd404bb; see NOTICE
and docs/opencode_engineer_spec.md): the session loop (a reply without a tool call ends it), the semantics of the
read / edit / write tools (line-numbered pages; an exact edit that must match once), output truncation with the full
text kept in a file, the continuation note after a reply cut at the output limit, and the compaction summary
template. Differences, each for a reason found in the benchmark traces: a command still running at its timeout is
killed rather than moved to the background, and processes left in the background are killed when the loop ends (an
opencode run waited 34 minutes for one); three identical tool calls in a row are refused; the loop reminds the model
once when it stops without the step's script, and runs the script itself when it stops without a current successful
final run.

Built on LangChain's `create_agent` with its `SummarizationMiddleware` (compaction, with the loop's own rule for when
it runs: `_compaction_middleware`) and `ModelRetryMiddleware`; the budgets (tool calls, wall time, tokens), the
output-limit continuation and the stop checks are one middleware here.
Every model reply and tool result is appended to `logs/step_N_loop_attempt_K.jsonl`.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Optional

MAX_LINES = 2000                 # tool output kept inline, as in opencode
DEFAULT_CONTEXT_TOKENS = 65536   # `PlanContext.engineer_loop_context_tokens`'s default
MAX_BYTES = 50 * 1024
_HEAD_SHARE = 0.4                # of a cut output: the first 40 % and the last 60 % (errors come last)
_GREP_MAX_MATCHES = 200
_GREP_MAX_FILE_BYTES = 4 * 1024 * 1024
_GLOB_MAX = 300
# The run's package directory, when `engineer_loop_install` is on and `engineer_loop_package_dir` is not set: in the
# run directory, hidden, and skipped by every walk of it (grep and glob from ".", the file states, the manifests).
PACKAGE_DIR_NAME = ".packages"
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".mypy_cache", ".pytest_cache", PACKAGE_DIR_NAME}
# Names of variables that hold a secret value (not a name, a directory or a file path that merely mentions one).
_SECRET_ENV = re.compile(r"(^|_)(API_?KEY|[A-Z]*_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|PRIVATE_KEY)$", re.I)
# Variables the shell never gets, whatever their name says: the endpoint registry names the key files, the agent
# socket lets `ssh` and `git push` act as the user.
_DROP_ENV = {"LLM_ENDPOINTS", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GOOGLE_APPLICATION_CREDENTIALS"}
# Paths no tool reads or writes and no shell command may name (besides the registry and its key files).
_DENIED_DIRS = ("~/.ssh", "~/.config/llm", "~/.aws", "~/.gnupg", "~/.config/gcloud", "~/.docker")
# File names of credentials, refused outside the run directory only (a run may write its own `run.env`; a CA bundle
# such as `cacert.pem` is not a credential, and private keys live under the denied directories).
_DENIED_NAMES = re.compile(r"(^|/)(\.env(\.[\w.-]+)?|[\w.-]*\.env|env\.sh|\.netrc|[\w.-]*\.key|id_(rsa|ed25519|ecdsa|dsa))$")
_MAX_READ_FILE = 20 * 1024 * 1024          # bytes `read` loads from one file
_MAX_SHELL_CAPTURE = 2 * 1024 * 1024       # bytes of a command's output read back (head and tail halves)
_WALK_MAX_FILES = 20_000
_WALK_MAX_S = 30.0
_REPEAT_LIMIT = 3
_MAX_REPEAT_REFUSALS = 4         # refusals in a row that end the loop (a model stuck on one call)
_MAX_LENGTH_CONTINUATIONS = 3
_MAX_BAD_CALL_NOTES = 5
_MAX_FINAL_RUN_TURNS = 3         # times a reply without a tool call is sent back for want of a successful final run
_MIN_FINAL_RUN_S = 30            # budget seconds the loop needs left to run the final script itself
_SUMMARY_RETRY_AFTER = 4         # model calls before a failed summary call is tried again
_SUMMARY_MODEL_FAILURES = 2      # requests in a row a summary model fails before the loop's model makes the rest
_SAVED_NOTE = re.compile(r"full output saved to \S+")
# A requirement the `install` tool takes: a distribution name, optional extras, optional version clauses. No URL,
# path, VCS reference, environment marker or pip option.
_VERSION_CLAUSE = r"(===|==|~=|!=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_-]+"
_REQUIREMENT = re.compile(r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[A-Za-z0-9._,\s-]+\])?\s*"
                          rf"({_VERSION_CLAUSE}\s*(,\s*{_VERSION_CLAUSE}\s*)*)?$")
# Shell commands refused when the `install` tool exists: package installers run directly.
_INSTALLER_CMD = re.compile(r"(^|[\s;&|(`$])(pip3?(\.\d+)?|uv|conda|mamba|micromamba)\s+(install|download|add|sync)\b"
                            r"|-m\s+pip\s+(install|download)\b|\buv\s+pip\b")
_INSTALL_TAIL = 6000             # characters of pip's output shown when it fails
# A page of a file read again with no change to the file and no command run since: from the
# `_REREAD_NOTE_AFTER`-th such read on, the result carries a note (`Toolbox.read`).
_REREAD_NOTE_AFTER = 2
# Shell commands that only show files: they neither change nor run anything, so they do not reset the count above.
_VIEW_CMD = re.compile(r"^\s*(cat|head|tail|sed\s+-n|less|more|nl|wc|ls|grep|rg|awk|file|stat|du)\b")
# A script re-attached after a compaction leaves the conversation at most this share of the compaction trigger.
_ATTACH_SHARE = 0.75


def normalise_name(name: str) -> str:
    """A distribution name normalised as PEP 503 does (`Foo_Bar.baz` → `foo-bar-baz`)."""
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def install_settings(ctx) -> dict:
    """The `install` tool's settings from the PlanContext (`engineer_loop_install_*`)."""
    allow = getattr(ctx, "engineer_loop_install_allow", None)
    return {"index_url": getattr(ctx, "engineer_loop_install_index_url", None),
            "pip_args": list(getattr(ctx, "engineer_loop_install_pip_args", None) or []),
            "allow": None if allow is None else sorted({normalise_name(a) for a in allow}),
            "replace": bool(getattr(ctx, "engineer_loop_install_replace", False)),
            "max_mb": float(getattr(ctx, "engineer_loop_install_max_mb", 3000) or 3000),
            "timeout_s": int(getattr(ctx, "engineer_loop_install_timeout_s", 900) or 900)}


def _tree_bytes(p: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def _merge_into(src: Path, dst: Path) -> None:
    """Move every entry of `src` into `dst`; directories present in both (`bin/`, a namespace package) are merged,
    a file present in both is replaced."""
    import shutil

    dst.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir()):
        target = dst / entry.name
        if entry.is_dir() and not entry.is_symlink() and target.is_dir() and not target.is_symlink():
            _merge_into(entry, target)
            continue
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()
        shutil.move(str(entry), str(target))


# ── output truncation ────────────────────────────────────────────────────


def truncate(text: str, full_path: Optional[Path] = None, max_lines: int = MAX_LINES,
             max_bytes: int = MAX_BYTES) -> tuple[str, bool]:
    """`text` cut to its head and tail when it is longer than `max_lines` lines or `max_bytes` bytes, with a note
    saying how much was left out and where the full text is (`full_path`, written here). (text, was_cut)."""
    lines = text.splitlines(keepends=True)
    if len(lines) <= max_lines and len(text.encode("utf-8", "replace")) <= max_bytes:
        return text, False
    head_lines, tail_lines = int(max_lines * _HEAD_SHARE), max_lines - int(max_lines * _HEAD_SHARE)
    head_bytes, tail_bytes = int(max_bytes * _HEAD_SHARE), max_bytes - int(max_bytes * _HEAD_SHARE)
    head, size = [], 0
    for ln in lines[:head_lines]:
        size += len(ln.encode("utf-8", "replace"))
        if size > head_bytes:
            break
        head.append(ln)
    tail, size = [], 0
    for ln in reversed(lines[len(head):][-tail_lines:]):
        size += len(ln.encode("utf-8", "replace"))
        if size > tail_bytes:
            break
        tail.append(ln)
    tail.reverse()
    if not head and not tail:        # one huge line: keep its two ends
        head, tail = [text[: head_bytes // 2]], [text[-tail_bytes // 2:]]
    omitted = len(lines) - len(head) - len(tail)
    where = ""
    if full_path is not None:
        try:
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(text, errors="replace")
            where = f"; full output saved to {full_path}"
        except OSError as e:
            where = f"; the full output could not be saved ({e})"
    note = (f"\n[... {omitted} of {len(lines)} lines omitted (showing lines 1-{len(head)} and "
            f"{len(lines) - len(tail) + 1}-{len(lines)}){where} ...]\n")
    head_text = "".join(head)
    return head_text + ("" if head_text.endswith("\n") or not head_text else "\n") + note + "".join(tail), True


# ── secrets ──────────────────────────────────────────────────────────────


class _Secrets:
    """What the loop must not see: the values of secret-looking environment variables and the endpoint registry's
    keys (for redaction), and the paths of key material (refused by every tool). Built once per process."""

    _inst = None

    def __init__(self):
        self.values: set = set()
        self.paths: list = [Path(os.path.expanduser(d)).resolve() for d in _DENIED_DIRS]
        for k, v in os.environ.items():
            if _SECRET_ENV.search(k) and v and len(v) >= 8:
                self.values.add(v)
        reg = os.environ.get("LLM_ENDPOINTS")
        if reg:
            self.paths.append(Path(os.path.expanduser(reg)).resolve())
            try:
                from cmbagent_lg.llms import endpoint_api_key, endpoints

                for e in endpoints().values():
                    if e.get("key_file"):
                        self.paths.append(Path(os.path.expanduser(e["key_file"])).resolve())
                    try:
                        key = endpoint_api_key(e)
                    except Exception:  # noqa: BLE001
                        key = None
                    if key and key != "EMPTY" and len(key) >= 8:
                        self.values.add(key)
            except Exception:  # noqa: BLE001 - a broken registry fails at the model call, not here
                pass

    @classmethod
    def get(cls) -> "_Secrets":
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst

    def denied(self, p: Path, root: Optional[Path] = None) -> bool:
        """`p` is credential material: under a denied directory, the registry or one of its key files, or, outside
        the run directory `root`, a file named like a credential."""
        try:
            p = p.resolve()
        except OSError:
            return True
        if any(p == d or d in p.parents for d in self.paths):
            return True
        inside = root is not None and (p == root or root in p.parents)
        return not inside and bool(_DENIED_NAMES.search(str(p)))

    def named_in(self, command: str, root: Optional[Path] = None) -> Optional[str]:
        """A denied path the command names in its text (plain, `~` and `$HOME` forms). Text only: see `Toolbox.shell`
        for the layers that do not depend on how a path is spelled."""
        home = os.path.expanduser("~")
        text = command.replace("$HOME", home).replace("${HOME}", home).replace("~", home)
        for d in self.paths:
            if str(d) in text or (str(d).startswith(home) and str(d)[len(home):] in command):
                return str(d)
        for tok in re.split(r"[\s;|&<>()'\"`=]+", text):
            if tok and _DENIED_NAMES.search(tok):
                p = Path(tok) if tok.startswith("/") else (root or Path.cwd()) / tok
                if self.denied(p, root):
                    return tok
        return None


_SANDBOX: list = []


def _sandbox_profile(paths) -> Optional[str]:
    """A macOS sandbox profile that denies reading and writing `paths`, when `sandbox-exec` works here (it does
    not inside another sandbox); None elsewhere."""
    if not _SANDBOX:
        ok = False
        if sys.platform == "darwin" and os.path.exists("/usr/bin/sandbox-exec"):
            try:
                ok = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
                                    capture_output=True, timeout=10).returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
        _SANDBOX.append(ok)
    if not _SANDBOX[0]:
        return None
    rules = " ".join(f'(subpath "{p}")' if Path(p).is_dir() else f'(literal "{p}")' for p in paths)
    return f"(version 1)(allow default)(deny file-read* file-write* {rules})"


def sandboxed(argv: list) -> list:
    """`argv` under the macOS sandbox profile that denies the credential paths, when the sandbox works here."""
    profile = _sandbox_profile([str(x) for x in _Secrets.get().paths])
    return ["/usr/bin/sandbox-exec", "-p", profile] + list(argv) if profile else list(argv)


def package_path(ctx, root) -> Optional[Path]:
    """The run's package directory when the loop may install packages (`engineer_loop_install`), else None."""
    if not getattr(ctx, "engineer_loop_install", False):
        return None
    where = getattr(ctx, "engineer_loop_package_dir", None)
    return Path(os.path.expanduser(where)).resolve() if where else Path(root).resolve() / PACKAGE_DIR_NAME


def loop_env(root, python: str, home, packages=None, lib=None) -> dict:
    """The environment of the loop's shell, and of the executor's run of a loop step's script: the engine's, without
    variables named like secrets, the endpoint registry, the agent socket or values pointing at credentials; the
    interpreter's directory first on PATH; a scratch HOME (`home`), so `~`, however a command spells it, reaches no
    credential, while the user's own site-packages stay importable; unbuffered Python and a non-interactive plotting
    backend; the run's package directory (`packages`, see `package_path`) first on PYTHONPATH, and before it the data
    pack's library directory (`lib`, `datapack.lib_path`), with bytecode writing off so no run writes into the pack."""
    sec = _Secrets.get()
    root = Path(root).resolve()
    env = {k: v for k, v in os.environ.items()
           if not _SECRET_ENV.search(k) and k not in _DROP_ENV and v not in sec.values
           and not (v.startswith("/") and sec.denied(Path(v), root))}
    env["PATH"] = str(Path(python).parent) + os.pathsep + env.get("PATH", "")
    import site

    env.setdefault("PYTHONUSERBASE", site.getuserbase())
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("MPLBACKEND", "Agg")
    if packages is not None:
        env["PYTHONPATH"] = os.pathsep.join([str(packages)] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep)
                                                               if p and p != str(packages)])
    if lib is not None:
        env["PYTHONPATH"] = os.pathsep.join([str(lib)] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep)
                                                          if p and p != str(lib)])
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def pack_env(env: Optional[dict], lib) -> Optional[dict]:
    """The environment of an executor's run outside the loop's policy (`env` None: the engine's own) with the data
    pack's library directory `lib` first on PYTHONPATH and bytecode writing off; `env` itself when `lib` is None."""
    if lib is None:
        return env
    out = dict(os.environ if env is None else env)
    out["PYTHONPATH"] = os.pathsep.join([str(lib)] + [p for p in out.get("PYTHONPATH", "").split(os.pathsep)
                                                      if p and p != str(lib)])
    out["PYTHONDONTWRITEBYTECODE"] = "1"
    return out


def loop_home(logs_dir, step_number: int) -> Path:
    """The scratch HOME of step `step_number`'s loop shell (and of the executor's run of its script)."""
    return Path(logs_dir) / f"step_{step_number}_loop_outputs" / "home"


def redact(text: str) -> str:
    """`text` with every known secret value replaced by [redacted]."""
    if not text:
        return text
    for v in _Secrets.get().values:
        if v in text:
            text = text.replace(v, "[redacted]")
    return text


def _read_capped(p: Path, cap: int) -> str:
    """A file's text, or its first and last `cap // 2` bytes with a note between them when it is longer."""
    try:
        size = p.stat().st_size
        with open(p, "rb") as fh:
            if size <= cap:
                return fh.read().decode("utf-8", "replace")
            head = fh.read(cap // 2)
            fh.seek(size - cap // 2)
            tail = fh.read()
    except OSError as e:
        return f"(output not readable: {e})"
    return (head.decode("utf-8", "replace") + f"\n[... {size - cap} bytes of output not read ...]\n"
            + tail.decode("utf-8", "replace"))


def _is_regular(p: Path) -> bool:
    try:
        return stat.S_ISREG(p.stat().st_mode)
    except OSError:
        return False


# ── tools ────────────────────────────────────────────────────────────────


class Toolbox:
    """The loop's tools, bound to the run directory. Reads may go anywhere (installed packages included); writes and
    edits only inside the run directory. No tool raises: a failure is returned as text the model reads."""

    def __init__(self, root, outputs_dir, script_path: str, shell_timeout: int, shell_timeout_max: int,
                 deadline: Optional[float] = None, python: Optional[str] = None, logs_dir=None,
                 step_number: int = 1, attempt: int = 1, packages=None, install: Optional[dict] = None,
                 pack=None):
        self.root = Path(root).resolve()
        # The run's data pack (`datapack.DataPack`); None: no `pack_read`/`pack_search` tools, no library on the path.
        self.pack = pack
        self.pack_reads: dict = {}          # entry id -> successful reads
        self.pack_hits: dict = {}           # entry id -> times it was among a search's results
        self.pack_searches = 0
        self.lib_in_shell = False           # a shell command line imported the pack's library
        # The run's package directory and the install settings (`install_settings`); None: no `install` tool.
        self.packages = Path(packages) if packages is not None else None
        self.install_cfg = dict(install or {})
        self._install_lock = threading.Lock()
        self.n_install = 0
        self.outputs_dir = Path(outputs_dir)
        self.script_rel = script_path
        self.script = (self.root / script_path).resolve()
        self.shell_timeout = int(shell_timeout)
        self.shell_timeout_max = int(max(shell_timeout_max, shell_timeout))
        self.deadline = deadline
        self.python = python or sys.executable
        self.groups: set[int] = set()       # process groups that may still have members
        self.n_shell = 0
        self._lock = threading.Lock()     # parallel tool calls share the counters
        self.calls = 0
        self.recent: list[str] = []
        self.script_runs: list[dict] = []   # runs of the step's script: mtime at start, exit code
        self.max_calls: Optional[int] = None
        self.refusals = 0                   # identical-call refusals in a row
        self.logs_dir = Path(logs_dir) if logs_dir is not None else self.root / "logs"
        self.step_number = int(step_number)
        self.attempt = int(attempt)
        self.final_runs: list[dict] = []    # records of the final runs (`final_run.execute`), oldest first
        self.inline_bytes = MAX_BYTES       # bytes of one tool result kept inline (`set_inline_cap`)
        self.tool_s = 0.0                   # seconds spent in tool calls (summed; parallel calls overlap)
        self.n_cut = 0
        # Pages read per file since the file last changed or a command ran, and the re-reads of those pages.
        self._pages: dict = {}
        self._rereads: dict = {}
        self.reread_notes = 0
        self.wall_budget: float = 0.0       # the loop's wall budget (seconds), for the final run's reserve
        # Runs of the step's script asked for and not made again, because an unchanged earlier run stands for them
        # (`unchanged_final_run`); `reuse_unchanged` from `engineer_loop_reuse_unchanged_run`.
        self.reused_final_runs: list = []
        self.reuse_unchanged = True
        self.last_rc, self.last_timed_out = None, False     # of the last plain shell command
        # With a workflow deadline: copy the step's outputs after each clean final run (`deadline.keep_clean_run`).
        self.copy_clean_runs = False

    # repeated reads
    def forget_reads(self, path: Optional[Path] = None) -> None:
        """Forget the pages read (of `path`, or of every file): after a change or a run, or after a compaction, a
        read is not a repeat."""
        with self._lock:
            if path is None:
                self._pages.clear()
                self._rereads.clear()
            else:
                self._pages.pop(str(path), None)
                self._rereads.pop(str(path), None)

    def _reread_note(self, p: Path, offset: int) -> str:
        """"" for a first read of this page since the file changed or a command ran; from the
        `_REREAD_NOTE_AFTER`-th re-read on, a note that the text is unchanged. A fleet loop read its own 977-line
        script page by page between compactions until its budget ran out three times without running it."""
        key = str(p)
        with self._lock:
            pages = self._pages.setdefault(key, set())
            if offset not in pages:
                pages.add(offset)
                return ""
            self._rereads[key] = n = self._rereads.get(key, 0) + 1
            if n < _REREAD_NOTE_AFTER:
                return ""
            self.reread_notes += 1
        return (f"\n[Note: you have read pages of {self._show(p)} again {n} times since it last changed or a command "
                "ran; its text is the same. Work from what you have read: edit it, run it, or write what you need "
                "into a scratch file, rather than read it again.]")

    # paths
    def _path(self, path: str) -> Path:
        p = Path(os.path.expanduser(str(path)))
        return (p if p.is_absolute() else self.root / p).resolve()

    def _inside(self, p: Path) -> bool:
        try:
            p.relative_to(self.root)
            return True
        except ValueError:
            return False

    def _show(self, p: Path) -> str:
        return str(p.relative_to(self.root)) if self._inside(p) else str(p)

    def _env(self) -> dict:
        return loop_env(self.root, self.python, self.outputs_dir.parent / "home", self.packages,
                        self.pack.lib_dir if self.pack is not None else None)

    # shell
    def shell(self, command: str, timeout_s: Optional[int] = None) -> str:
        self.last_rc, self.last_timed_out = None, False
        if not command or not command.strip():
            return "Error: empty command."
        if self.pack is not None and self.pack.lib_import and not self.lib_in_shell:
            from cmbagent_lg.datapack import imports_module

            self.lib_in_shell = imports_module(command, self.pack.lib_import)
        bad = _Secrets.get().named_in(command, self.root)
        if bad:
            return f"Error: the command names {bad}, which holds credentials; it was not run."
        if self.packages is not None and _INSTALLER_CMD.search(command):
            return ("Error: Python packages are added with the `install` tool, which records them and makes them "
                    "importable from the step's script; the command was not run.")
        from cmbagent_lg.self_debug import final_run as _fr

        form = _fr.final_run_form(command, self.root, self.script, self.python)
        if form is None:
            split = _fr.prefixed_final_run(command, self.root, self.script, self.python)
            if split is not None:
                # `<commands> && <run of the step's script>`: the commands first, as any command, then the run as the
                # final run, from the state they left.
                before = self.shell(split["prefix"], timeout_s=timeout_s)
                if split["gate"] == "&&" and (self.last_rc != 0 or self.last_timed_out):
                    return before
                return (before.rstrip("\n") + "\n" if before.strip() and before.strip() != "(no output)" else "") + \
                    self.shell(split["rest"], timeout_s=timeout_s)
        if form is not None:
            # The engine's own command, or the same run wrapped in what only changes its display or its time limit
            # (`final_run_form`): run as the executor runs it and recorded, with the shell's default timeout unless
            # more is asked for. A run stopped before the step's execution timeout does not count as the final run
            # (`final_run_state`): the loop then runs the script itself with the full timeout.
            same = None if form.get("force") else self.unchanged_final_run()
            if same is not None:
                return self._reused(command, form, same)
            asked = timeout_s or form.get("timeout_s")
            t = self.shell_timeout if not asked else max(1, min(int(asked), self.shell_timeout_max))
            if self.deadline is not None:
                t = max(1, min(t, int(self.deadline - time.time()) + 1))
            rec = self.final_run(t, by="model")
            if command.strip() == f"python {self.script_rel}":
                return self.final_run_text(rec)
            return self._as_asked(command, form, rec)
        t = self.shell_timeout if not timeout_s else max(1, min(int(timeout_s), self.shell_timeout_max))
        if self.deadline is not None:
            t = max(1, min(t, int(self.deadline - time.time()) + 1))
        cap = self.exploration_cap()
        capped = cap is not None and t > cap
        if capped:
            t = max(1, int(cap))
        if not _VIEW_CMD.match(command):
            self.forget_reads()             # a command may change files or show what the code does
        with self._lock:
            self.n_shell += 1
            out_path = self.outputs_dir / f"shell_{self.n_shell:03d}.txt"
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        # A run of the step's script: an interpreter, options other than -c/-m, then the script's path as a word.
        runs_script = any(re.search(r"python[\d.]*\s+(?:-(?![cm]\b)\S+\s+)*" + re.escape(path) + r"(?=$|[\s;&|)])",
                                    command)
                          for path in (self.script_rel, "./" + self.script_rel, str(self.script)))
        mtime = self.script.stat().st_mtime if runs_script and self.script.exists() else None
        t0 = time.time()
        timed_out = False
        with open(out_path, "wb") as fh:
            argv = sandboxed(["/bin/bash", "-c", command])
            try:
                proc = subprocess.Popen(argv, cwd=str(self.root), stdout=fh,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        start_new_session=True, env=self._env())
            except OSError as e:
                return f"Error: the command could not be started: {e}"
            self.groups.add(proc.pid)
            try:
                rc = proc.wait(timeout=t)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_group(proc.pid)
                rc = proc.wait()
        elapsed = time.time() - t0
        text = redact(_read_capped(out_path, _MAX_SHELL_CAPTURE))
        shown, cut = truncate(text, None, max_bytes=self.inline_bytes)
        if cut:
            shown, _ = truncate(text, out_path, max_bytes=self.inline_bytes)
        else:
            out_path.unlink(missing_ok=True)
        background = _group_alive(proc.pid)
        if not background:
            self.groups.discard(proc.pid)
        self.last_rc, self.last_timed_out = rc, timed_out
        if runs_script:
            self.script_runs.append({"mtime": mtime, "rc": rc, "timed_out": timed_out, "wall_s": round(elapsed, 1),
                                     "timeout_s": t, "traceback": "Traceback (most recent call last)" in text,
                                     "by": "shell"})
        notes = []
        if timed_out:
            notes.append(f"Timed out after {t} s: the command and every process it started were killed.")
            if capped:
                notes.append(f"Its time was cut to what is left before the step's final run must start "
                             f"({self.final_run_reserve():.0f} s are kept for it).")
        elif rc != 0:
            notes.append(f"Exit code: {rc}")
        if background and not timed_out:
            notes.append(f"Processes this command left running in the background (process group {proc.pid}) are "
                         "killed when the step ends.")
        if elapsed > 30:
            notes.append(f"Wall time: {elapsed:.0f} s")
        body = shown.rstrip("\n") if shown.strip() else "(no output)"
        return body + ("\n\n" + "\n".join(notes) if notes else "")

    def unchanged_final_run(self) -> Optional[dict]:
        """The last final run when it may stand for a new one: reuse is on (`reuse_unchanged`), it exited 0 without
        timing out, and nothing it depends on changed since (`final_run.still_current`, strict: the script, every
        file under `codebase/`, so a local module it imports, and the run directory); None otherwise. A full run of
        a step's script read about 300 GB in one benchmark case, and the loop ran it again unchanged."""
        if not self.reuse_unchanged or not self.final_runs:
            return None
        from cmbagent_lg.self_debug import final_run as _fr

        rec = self.final_runs[-1]
        if not _fr.succeeded(rec):
            return None
        try:
            current, _ = _fr.still_current(rec, self.root, script=self.script, strict=True)
        except Exception:  # noqa: BLE001 - when in doubt, run it
            return None
        return rec if current else None

    def _reused(self, command: str, form: dict, rec: dict) -> str:
        """The result of a run of the step's script that was not made again (`unchanged_final_run`): the recorded
        run's output as the command asks for it, with a note naming the run and the prefix that forces a new one;
        recorded in `reused_final_runs`."""
        from cmbagent_lg.self_debug import final_run as _fr

        with self._lock:
            self.reused_final_runs.append({"command": command[:300], "seconds": round(float(rec.get("wall_s") or 0), 1),
                                           "run_ended": rec.get("ended"), "record_sha256": rec.get("record_sha256")})
        note = (f"(Not run again: neither {self.script_rel} nor anything it depends on in the run directory changed "
                f"since its run that ended at {rec.get('ended')} (exit 0, {float(rec.get('wall_s') or 0):.0f} s), "
                f"shown above; that run still counts as the final run. To run it again anyway, for a script that "
                f"reads state outside the run directory, start the command with {_fr.FORCE_PREFIX}.)")
        if command.strip() == f"python {self.script_rel}":
            return self.final_run_text(rec) + "\n" + note
        return self._as_asked(command, form, rec, note=note)

    def _as_asked(self, command: str, form: dict, rec: dict, note: Optional[str] = None) -> str:
        """The result of a final run the model asked for in a wrapped form (`final_run.final_run_form`): the run's
        output written where the command redirected it, passed through its display filter, followed by what the
        commands after it show (`$?` and `${PIPESTATUS[0]}` read as the run's exit code), and the run's notes."""
        from cmbagent_lg.self_debug import final_run as _fr

        out = _fr.read_stream(rec["stdout_path"], _MAX_SHELL_CAPTURE)
        err = _fr.read_stream(rec["stderr_path"], _MAX_SHELL_CAPTURE)
        both = out + ("" if not err or out.endswith("\n") or not out else "\n") + err
        merged = "2>&1" in command
        shown = both if merged or not form.get("redirect") else out
        notes = []
        stdout_away = False
        for op, path in form.get("redirect") or []:
            body = {"2>": err, "&>": both, "&>>": both}.get(op, both if merged else out)
            stdout_away = stdout_away or op not in ("2>",)
            if path == "/dev/null":
                continue
            target = self._path(path)
            if _Secrets.get().denied(target, self.root):
                notes.append(f"{path} holds credentials; the output was not written there.")
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "a" if op.endswith(">>") else "w") as fh:
                    fh.write(redact(body))
            except OSError as e:
                notes.append(f"The output could not be written to {path}: {e}")
        text = "" if stdout_away else shown
        written = [p for op, p in form.get("redirect") or [] if p != "/dev/null"] + _fr.tee_targets(form.get("filter"))
        if form.get("filter") and text:
            try:
                r = subprocess.run(["/bin/bash", "-c", form["filter"]], input=text, capture_output=True, text=True,
                                   cwd=str(self.root), timeout=60, env=self._env())
                text = r.stdout
            except (OSError, subprocess.SubprocessError):
                pass
        text = redact(text)
        text, _ = truncate(text, None, max_bytes=self.inline_bytes)
        if written:
            # What the command's own streams wrote is part of the run, not a change after it.
            try:
                kept = _fr.absorb_stream_outputs(rec, self.root, self.script, self.logs_dir, self.step_number, written)
            except Exception as e:  # noqa: BLE001 - the run then reads as changed, as before
                kept = {"not_absorbed": f"{type(e).__name__}: {e}"}
            if kept.get("not_absorbed"):
                print(f"[engineer_loop] step {self.step_number}: the files this run's command wrote are not part of "
                      f"its record ({kept['not_absorbed']})", file=sys.stderr, flush=True)
        if form.get("after"):
            rc = str(rec["returncode"])
            after = re.sub(r"\$\{PIPESTATUS\[0\]\}|\$PIPESTATUS|\$\?", rc, form["after"])
            text = text.rstrip("\n") + ("\n" if text.strip() else "") + self.shell(after)
        tail = self.final_run_text(rec).rsplit("\n\n", 1)[-1]
        return ((text.rstrip("\n") if text.strip() else "(no output shown)") + "\n\n" + "\n".join(notes + [tail])
                + "\n" + (note or f"(This command runs {self.script_rel} as the engine does: it was run and recorded as "
                                  "the step's final run, and its output written and shown as the command asks.)"))

    def set_inline_cap(self, nbytes: int) -> None:
        """Bound one tool result kept inline to `nbytes` (`inline_cap_bytes`); the rest stays in a saved file."""
        self.inline_bytes = int(nbytes)

    # the final run
    def final_run(self, timeout: float, by: str) -> dict:
        """Run the step's script as the engine runs it (`final_run.execute`): the engine's interpreter on the
        script's absolute path, from the run directory, no arguments, stdout and stderr apart; recorded."""
        from cmbagent_lg.self_debug import final_run as _fr

        argv = sandboxed([self.python, str(self.script)])
        mtime = self.script.stat().st_mtime if self.script.exists() else None
        self.forget_reads()
        with self._lock:
            self.n_shell += 1
        rec = _fr.execute(argv, self.root, self.script, self.python, self._env(), self.logs_dir, self.outputs_dir,
                          timeout, self.step_number, self.attempt, by, on_start=self.groups.add, kill=kill_group)
        for g in list(self.groups):
            if not _group_alive(g):
                self.groups.discard(g)
        if self.copy_clean_runs and _fr.succeeded(rec):
            from cmbagent_lg.workflow.deadline import keep_clean_run

            try:
                keep_clean_run(self.root, self.step_number, self.attempt)
            except Exception as e:  # noqa: BLE001 - the copy is a safeguard, never a cause of failure
                print(f"[engineer_loop] step {self.step_number}: no copy of the clean run's outputs ({e})", file=sys.stderr,
                      flush=True)
        with self._lock:
            self.final_runs.append(rec)
            self.script_runs.append({"mtime": mtime, "rc": rec["returncode"], "timed_out": rec["timed_out"],
                                     "wall_s": rec.get("wall_s"), "timeout_s": rec.get("timeout_s"),
                                     "traceback": _has_traceback(rec.get("stderr_path")), "by": "final_run"})
        return rec

    def final_run_text(self, rec: dict) -> str:
        """What a final run printed (stdout, then stderr under a marker), cut as any shell output, with its exit
        code, wall time and the note that it was recorded."""
        from cmbagent_lg.self_debug import final_run as _fr

        out = _fr.read_stream(rec["stdout_path"], _MAX_SHELL_CAPTURE)
        err = _fr.read_stream(rec["stderr_path"], _MAX_SHELL_CAPTURE)
        text = out
        if err.strip():
            text += ("" if not text or text.endswith("\n") else "\n") + "--- stderr ---\n" + err
        text = redact(text)
        shown, cut = truncate(text, None, max_bytes=self.inline_bytes)
        if cut:
            shown, _ = truncate(text, Path(rec["stdout_path"]).with_suffix(".txt"), max_bytes=self.inline_bytes)
        notes = []
        if rec["timed_out"]:
            notes.append(f"Timed out after {rec['timeout_s']} s: the script and every process it started were killed.")
        elif rec["returncode"] != 0:
            notes.append(f"Exit code: {rec['returncode']}")
        notes.append(f"Wall time: {rec['wall_s']:.0f} s. Final run of {self.script_rel} as the engine runs it; "
                     f"recorded ({len(rec.get('written') or [])} file(s) written).")
        silent = self.silent_entry_point(rec)
        if silent:
            notes.append(silent)
        body = shown.rstrip("\n") if shown.strip() else "(no output)"
        return body + "\n\n" + "\n".join(notes)

    # the wall reserve
    def expected_run_s(self) -> float:
        """How long a full run of the step's script is expected to take: the latest run that ended on its own (not
        stopped at a timeout), or, when a later run was stopped, the longer of the two. 0 without a run."""
        done = [float(r.get("wall_s") or 0) for r in self.script_runs if not r.get("timed_out")]
        cut = [float(r.get("wall_s") or 0) for r in self.script_runs if r.get("timed_out")]
        last = done[-1] if done else 0.0
        if self.script_runs and self.script_runs[-1].get("timed_out"):
            last = max(last, cut[-1])
        return last

    def final_run_reserve(self) -> float:
        """Seconds of the wall budget kept for the step's final run: 1.25 times the expected run (`expected_run_s`)
        plus a minute, at least a tenth of the wall budget, at most the step's execution timeout plus a minute and
        half the wall budget."""
        if not self.wall_budget:
            return 0.0
        want = max(1.25 * self.expected_run_s(), 0.1 * self.wall_budget) + 60
        return min(want, self.shell_timeout_max + 60, 0.5 * self.wall_budget)

    def exploration_cap(self) -> Optional[float]:
        """The longest a command other than the final run may take now: the wall time left less the final run's
        reserve, while the script exists and has no current successful final run; None otherwise."""
        if self.deadline is None or not self.wall_budget or not self.script.exists():
            return None
        if self.final_runs and self.final_run_state()[0] == "ok":
            return None
        return max(1.0, self.deadline - time.time() - self.final_run_reserve())

    def final_run_state(self) -> tuple:
        """(state, record, why) of the last final run: "none" (no final run yet), "stale" (the script, another
        script of `codebase/` or the run directory changed after it), "failed" (still current, but it did not exit 0
        in time) or "ok"."""
        from cmbagent_lg.self_debug import final_run as _fr

        if not self.final_runs:
            return "none", None, "the script has not been run as the engine runs it"
        rec = self.final_runs[-1]
        # A run stopped at the wall budget's end, before the execution timeout, does not replace an earlier
        # successful run that is still current.
        if rec.get("timed_out") and int(rec.get("timeout_s") or 0) < self.shell_timeout_max:
            for older in reversed(self.final_runs[:-1]):
                if _fr.succeeded(older) and _fr.still_current(older, self.root, script=self.script, strict=False)[0]:
                    return "ok", older, ""
        current, why = _fr.still_current(rec, self.root, script=self.script, strict=False)
        if not current:
            return "stale", rec, why
        if rec["timed_out"] and int(rec.get("timeout_s") or 0) < self.shell_timeout_max:
            return "stale", rec, (f"the last run was stopped at {rec.get('timeout_s')} s, before the step's execution "
                                  f"timeout of {self.shell_timeout_max} s")
        if not _fr.succeeded(rec):
            return "failed", rec, f"exit code {rec['returncode']}" + (", timed out" if rec["timed_out"] else "")
        return "ok", rec, ""

    # files
    def read(self, path: str, offset: int = 1, limit: int = MAX_LINES) -> str:
        p = self._path(path)
        if _Secrets.get().denied(p, self.root):
            return f"Error: {path} holds credentials; it is not readable."
        if not p.exists():
            return f"Error: no such file or directory: {path}"
        offset = max(1, int(offset or 1))
        limit = max(1, min(int(limit or MAX_LINES), MAX_LINES))
        if p.is_dir():
            entries = sorted(e.name + ("/" if e.is_dir() else "") for e in p.iterdir())
            page, size = [], 400
            for e in entries[offset - 1: offset - 1 + limit]:
                size += len(e.encode("utf-8", "replace")) + 1
                if size > self.inline_bytes and page:
                    break
                page.append(e)
            out = [f"Directory {self._show(p)}, entries {offset}-{offset + len(page) - 1} of {len(entries)}"] + page
            if offset - 1 + len(page) < len(entries):
                out.append(f"[more entries: continue with offset {offset + len(page)}]")
            return "\n".join(out)
        if not _is_regular(p):
            return f"Error: {path} is not a regular file (a device, a pipe or a socket); it is not read."
        try:
            size = p.stat().st_size
            with open(p, "rb") as fh:
                raw = fh.read(_MAX_READ_FILE)
        except OSError as e:
            return f"Error: cannot read {path}: {e}"
        if b"\x00" in raw[:8192]:
            return f"{self._show(p)} is a binary file ({size} bytes); inspect it with code instead."
        lines = raw.decode("utf-8", "replace").splitlines()
        if size > _MAX_READ_FILE:
            lines.append(f"[the file has {size} bytes; only its first {_MAX_READ_FILE} were read: use grep or code]")
        if offset > len(lines) and lines:
            return f"Error: offset {offset} is past the end; {self._show(p)} has {len(lines)} lines."
        # A page is sized in UTF-8 bytes, line-number prefixes, header and continuation line included, so it is never
        # cut again on its way to the model and its header is always true.
        out, size, last = [], 400, offset - 1
        for i in range(offset - 1, min(len(lines), offset - 1 + limit)):
            line = lines[i] if len(lines[i]) <= 2000 else lines[i][:2000] + " [line cut at 2000 characters]"
            entry = f"{i + 1}: {line}"
            size += len(entry.encode("utf-8", "replace")) + 1
            if size > self.inline_bytes and out:
                break
            out.append(entry)
            last = i + 1
        head = f"File {self._show(p)}, lines {offset}-{last} of {len(lines)}"
        tail = [f"[more lines: continue with offset {last + 1}]"] if last < len(lines) else []
        return "\n".join([head] + out + tail) + self._reread_note(p, offset)

    def write(self, path: str, content: str) -> str:
        with self._lock:
            return self._write(path, content)

    def _write(self, path: str, content: str) -> str:
        p = self._path(path)
        if not self._inside(p) or _Secrets.get().denied(p, self.root):
            return f"Error: {path} is outside the run directory; write only inside it."
        if p.is_dir():
            return f"Error: {path} is a directory."
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        self._pages.pop(str(p), None)
        self._rereads.pop(str(p), None)
        return f"Wrote {content.count(chr(10)) + (0 if content.endswith(chr(10)) or not content else 1)} lines " \
               f"({len(content.encode())} bytes) to {self._show(p)}"

    def edit(self, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        with self._lock:          # parallel edits of one file must not lose one another
            return self._edit(path, old_string, new_string, replace_all)

    def _edit(self, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        p = self._path(path)
        if not self._inside(p) or _Secrets.get().denied(p, self.root):
            return f"Error: {path} is outside the run directory; edit only inside it."
        if not p.is_file():
            return f"Error: no such file: {path}"
        if old_string == new_string:
            return "Error: old_string and new_string are the same."
        if not old_string:
            return "Error: old_string is empty; use write to create or replace a whole file."
        text = p.read_text(errors="replace")
        n = text.count(old_string)
        if n == 0:
            hint = ""
            if re.match(r"^\s*\d+: ", old_string):
                hint = " It starts with a line-number prefix from `read`; leave the prefix out."
            return (f"Error: old_string was not found in {self._show(p)}. Read the current text of the lines you "
                    f"want to change and copy it exactly, indentation included.{hint}")
        if n > 1 and not replace_all:
            return (f"Error: found {n} matches of old_string in {self._show(p)}, but expected exactly one. Add "
                    "surrounding lines to make it unique, or set replace_all to replace every occurrence.")
        p.write_text(text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1))
        self._pages.pop(str(p), None)
        self._rereads.pop(str(p), None)
        return f"Edited {self._show(p)} ({n if replace_all else 1} replacement{'s' if replace_all and n > 1 else ''})"

    def grep(self, pattern: str, path: str = ".", include: Optional[str] = None) -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"Error: invalid regular expression: {e}"
        base = self._path(path)
        sec = _Secrets.get()
        if sec.denied(base, self.root):
            return f"Error: {path} holds credentials; it is not searched."
        if not base.exists():
            return f"Error: no such file or directory: {path}"
        files = [base] if base.is_file() else _walk(base)
        hits, n_files, n_seen, t0 = [], 0, 0, time.time()
        for f in files:
            n_seen += 1
            if n_seen > _WALK_MAX_FILES or time.time() - t0 > _WALK_MAX_S:
                hits.append(f"[stopped after {n_seen - 1} files or {_WALK_MAX_S:.0f} s; narrow the path]")
                break
            if include and not fnmatch.fnmatch(f.name, include):
                continue
            if not _is_regular(f) or sec.denied(f, self.root):
                continue
            try:
                if f.stat().st_size > _GREP_MAX_FILE_BYTES:
                    continue
                raw = f.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            n_files += 1
            for i, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{self._show(f)}:{i}: {line[:300]}")
                    if len(hits) >= _GREP_MAX_MATCHES:
                        return "\n".join(hits) + f"\n[stopped at {_GREP_MAX_MATCHES} matches; narrow the pattern " \
                                                  "or the path]"
        return "\n".join(hits) if hits else f"No match in {n_files} file(s)."

    def glob(self, pattern: str, path: str = ".") -> str:
        base = self._path(path)
        if _Secrets.get().denied(base, self.root):
            return f"Error: {path} holds credentials; it is not listed."
        if not base.is_dir():
            return f"Error: not a directory: {path}"
        found, t0 = [], time.time()
        try:
            for p in base.glob(pattern):
                if not (set(p.parts) & _SKIP_DIRS):
                    found.append(p)
                if len(found) > _WALK_MAX_FILES or time.time() - t0 > _WALK_MAX_S:
                    break
        except (ValueError, OSError) as e:
            return f"Error: {e}"
        found.sort(key=lambda p: str(p))
        out = [self._show(p) + ("/" if p.is_dir() else "") for p in found[:_GLOB_MAX]]
        if len(found) > _GLOB_MAX:
            out.append(f"[{len(found) - _GLOB_MAX} more; narrow the pattern]")
        return "\n".join(out) if out else "No file matches."

    # data pack
    def pack_read(self, id: str) -> str:
        if self.pack is None:
            return "Error: this run has no data pack."
        from cmbagent_lg.datapack import read_entry

        text, got = read_entry(self.pack, id)
        if got is not None:
            with self._lock:
                self.pack_reads[got] = self.pack_reads.get(got, 0) + 1
        return text

    def pack_search(self, query: str) -> str:
        if self.pack is None:
            return "Error: this run has no data pack."
        from cmbagent_lg.datapack import search_text

        text, ids = search_text(self.pack, query)
        with self._lock:
            self.pack_searches += 1
            for i in ids:
                self.pack_hits[i] = self.pack_hits.get(i, 0) + 1
        return text

    def pack_usage(self, written=()) -> Optional[dict]:
        """The loop's use of the data pack, for its end record: the pack (name, version, content hash), the reads
        per entry, the searches and how often each entry was among their results, and whether the pack's library
        was imported, read statically from the shell's command lines, the step's script and the Python files the
        loop wrote (`lib_imported_in`). None without a pack."""
        if self.pack is None:
            return None
        from cmbagent_lg.datapack import imports_module, record

        where = ["shell"] if self.lib_in_shell else []
        if self.pack.lib_import:
            files = [self.script_rel] + [w for w in written if str(w).endswith(".py") and w != self.script_rel]
            scratch = self.root / "codebase" / f"step_{self.step_number}_scratch"
            if scratch.is_dir():
                files += sorted(p.relative_to(self.root).as_posix() for p in scratch.rglob("*.py"))[:200]
            for rel in files:
                p = self.root / rel
                try:
                    if _is_regular(p) and p.stat().st_size <= _MAX_READ_FILE and imports_module(
                            p.read_text(errors="replace"), self.pack.lib_import):
                        where.append(str(rel))
                except OSError:
                    continue
        with self._lock:
            return {**record(self.pack), "reads": dict(sorted(self.pack_reads.items())),
                    "searches": self.pack_searches, "search_hits": dict(sorted(self.pack_hits.items())),
                    "lib_imported": bool(where), "lib_imported_in": where}

    # state read by the loop
    # install
    def _pip_env(self) -> dict:
        """The shell's environment without pip's own configuration variables (`PIP_*`: PIP_USER, PIP_TARGET,
        PIP_PREFIX, PIP_CONFIG_FILE, ...), which would redirect or refuse the tool's install; `--isolated` keeps
        pip's configuration files out as well. The index and options come from the settings alone."""
        return {k: v for k, v in self._env().items() if not k.upper().startswith("PIP_")}

    def _pip(self, args: list, timeout: float, out_path: Path) -> tuple:
        """(exit code or None at the timeout, output) of `python -m pip --isolated <args>` under the shell's
        policy, without pip's configuration variables and files (`_pip_env`)."""
        argv = sandboxed([self.python, "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-input"]
                         + list(args))
        with open(out_path, "wb") as fh:
            try:
                proc = subprocess.Popen(argv, cwd=str(self.root), stdout=fh, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, start_new_session=True, env=self._pip_env())
            except OSError as e:
                return 1, f"pip could not be started: {e}"
            self.groups.add(proc.pid)
            try:
                rc = proc.wait(timeout=max(1.0, timeout))
            except subprocess.TimeoutExpired:
                kill_group(proc.pid)
                proc.wait()
                rc = None
            self.groups.discard(proc.pid)
        return rc, redact(_read_capped(out_path, _MAX_SHELL_CAPTURE))

    def _installed(self, names: list) -> dict:
        """{normalised name: version} of the distributions among `names` that the shell's Python already finds."""
        code = ("import json, sys, importlib.metadata as m, re\n"
                "n = lambda s: re.sub(r'[-_.]+', '-', s).lower()\n"
                "want = set(json.loads(sys.argv[1])); out = {}\n"
                "for d in m.distributions():\n"
                "    k = n(d.metadata['Name'] or '')\n"
                "    if k in want and k not in out: out[k] = d.version\n"
                "print(json.dumps(out))\n")
        try:
            r = subprocess.run(sandboxed([self.python, "-c", code, json.dumps(sorted(set(names)))]), cwd=str(self.root),
                               env=self._env(), capture_output=True, text=True, timeout=120)
            return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else {}
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            return {}

    def _log_install(self, rec: dict) -> None:
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with open(self.logs_dir / "installs.jsonl", "a") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except OSError:
            pass

    def install(self, packages: list) -> str:
        """Install `packages` (requirements such as `name` or `name==1.2`) into the run's package directory: pip
        resolves them against the installed environment (a dry run), what is missing is installed at the resolved
        versions without dependencies into a staging directory, measured, and moved into the package directory.
        Refused: a requirement that is not a plain name with optional extras and versions; a name off the allowed
        list; an install that replaces an installed distribution (unless allowed) or exceeds the size cap."""
        import shutil

        if self.packages is None:
            return "Error: installing packages is not enabled in this run."
        if isinstance(packages, str):
            packages = [packages]
        specs = [str(p).strip() for p in (packages or []) if str(p).strip()]
        if not specs:
            return "Error: no package given."
        bad = [s for s in specs if not _REQUIREMENT.match(s)]
        if bad:
            return ("Error: not a package requirement: " + ", ".join(repr(s) for s in bad) + ". Give a distribution "
                    "name with optional extras and version clauses (`name`, `name==1.2`, `name[extra]>=2`); URLs, "
                    "paths and pip options are not accepted.")
        cfg = self.install_cfg
        names = [normalise_name(_REQUIREMENT.match(s).group("name")) for s in specs]
        if cfg.get("allow") is not None:
            off = [s for s, n in zip(specs, names) if n not in cfg["allow"]]
            if off:
                return ("Error: not installable in this run: " + ", ".join(off) + ". Installable: "
                        + (", ".join(cfg["allow"]) or "nothing") + ".")
        with self._install_lock:
            self.n_install += 1
            work = self.outputs_dir / f"install_{self.n_install:03d}"
            stage = work / "stage"
        t0 = time.time()
        rec = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "step": self.step_number,
               "attempt": self.attempt, "requested": specs, "package_dir": str(self.packages)}

        def finish(status: str, text: str, **more) -> str:
            rec.update(status=status, wall_s=round(time.time() - t0, 1), **more)
            self._log_install(rec)
            return text

        index = (["--index-url", cfg["index_url"]] if cfg.get("index_url") else []) + list(cfg.get("pip_args") or [])
        with self._install_lock:
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True, exist_ok=True)
            budget = float(cfg.get("timeout_s") or 900)
            if self.deadline is not None:
                budget = min(budget, self.deadline - time.time())
            if budget < 10:
                return finish("refused", "Error: the step's time budget leaves no time for an install.")
            report = work / "report.json"
            rc, out = self._pip(["install", "--dry-run", "--quiet", "--report", str(report)] + index + specs,
                                budget, work / "resolve.txt")
            if rc != 0:
                why = "timed out" if rc is None else f"exit code {rc}"
                return finish("resolve_failed", f"Error: pip could not resolve {', '.join(specs)} ({why}):\n"
                              + out[-_INSTALL_TAIL:], output=out[-_INSTALL_TAIL:])
            try:
                items = json.loads(report.read_text()).get("install") or []
            except (OSError, ValueError) as e:
                return finish("resolve_failed", f"Error: pip's resolution report could not be read ({e}).")
            plan = []
            for it in items:
                md = it.get("metadata") or {}
                dl = it.get("download_info") or {}
                plan.append({"name": md.get("name"), "version": md.get("version"), "url": dl.get("url"),
                             "sha256": ((dl.get("archive_info") or {}).get("hashes") or {}).get("sha256"),
                             "requested": bool(it.get("requested"))})
            if not plan:
                have = self._installed(names)
                return finish("satisfied", "Already installed, nothing to do: "
                              + ", ".join(f"{n} {have.get(n, '')}".strip() for n in names) + ".")
            if any(not p["name"] or not p["version"] for p in plan):
                return finish("resolve_failed", "Error: pip's resolution report lacks a name or version.", plan=plan)
            have = self._installed([normalise_name(p["name"]) for p in plan])
            replaced = [f"{p['name']} {have[normalise_name(p['name'])]} -> {p['version']}" for p in plan
                        if normalise_name(p["name"]) in have]
            if replaced and not cfg.get("replace"):
                return finish("refused_replace",
                              "Not installed: the resolution would replace installed packages: " + "; ".join(replaced)
                              + ". Ask for a version of the package whose requirements the installed packages "
                              "satisfy (`name==<version>`), or do without it.", plan=plan, replaced=replaced)
            pins = [f"{p['name']}=={p['version']}" for p in plan]
            budget = float(cfg.get("timeout_s") or 900) - (time.time() - t0)
            if self.deadline is not None:
                budget = min(budget, self.deadline - time.time())
            rc, out = self._pip(["install", "--no-deps", "--no-compile", "--target", str(stage)] + index + pins,
                                budget, work / "install.txt")
            if rc != 0:
                shutil.rmtree(stage, ignore_errors=True)
                why = "timed out" if rc is None else f"exit code {rc}"
                return finish("install_failed", f"Error: pip could not install {', '.join(pins)} ({why}):\n"
                              + out[-_INSTALL_TAIL:], plan=plan, output=out[-_INSTALL_TAIL:])
            size_mb = _tree_bytes(stage) / 1e6 if stage.exists() else 0.0
            if size_mb > float(cfg.get("max_mb") or 3000):
                shutil.rmtree(stage, ignore_errors=True)
                return finish("refused_size", f"Not installed: {', '.join(pins)} take {size_mb:.0f} MB, over this "
                              f"run's cap of {cfg.get('max_mb'):.0f} MB.", plan=plan, size_mb=round(size_mb, 1))
            if stage.exists():
                # An earlier install of the same distribution in the package directory: its metadata goes, so only
                # one version of it is listed there.
                if self.packages.is_dir():
                    gone = {normalise_name(p["name"]) for p in plan}
                    for d in self.packages.glob("*.dist-info"):
                        if normalise_name(d.name[:-len(".dist-info")].rsplit("-", 1)[0]) in gone:
                            shutil.rmtree(d, ignore_errors=True)
                _merge_into(stage, self.packages)
            shutil.rmtree(stage, ignore_errors=True)
        where = self._show(self.packages)
        text = (f"Installed into {where} ({size_mb:.0f} MB, {time.time() - t0:.0f} s): " + ", ".join(pins)
                + (" (replacing " + "; ".join(replaced) + ")" if replaced else "")
                + ". The directory is first on PYTHONPATH in the shell and in the run of the step's script.")
        return finish("installed", text, plan=plan, replaced=replaced, size_mb=round(size_mb, 1))

    def silent_entry_point(self, rec: Optional[dict]) -> Optional[str]:
        """The diagnosis of a final run that exited 0 with empty output because the script's entry point is never
        called (`static_preflight.silent_entry_point_diagnosis`); None for any other run."""
        if not rec or not self.script.exists():
            return None
        try:
            from cmbagent_lg.self_debug import final_run as _fr
            from cmbagent_lg.self_debug.static_preflight import silent_entry_point_diagnosis

            return silent_entry_point_diagnosis(self.script.read_text(errors="replace"), rec.get("returncode"),
                                                _fr.read_stream(rec["stdout_path"], 4096),
                                                _fr.read_stream(rec["stderr_path"], 4096), f"`{self.script_rel}`")
        except Exception:  # noqa: BLE001 - a diagnosis never breaks the loop
            return None

    def script_ran_since_change(self) -> bool:
        """True when the step's script exists and its last run, made after its last change, exited 0."""
        if not self.script.exists() or not self.script_runs:
            return False
        last = self.script_runs[-1]
        return last["mtime"] == self.script.stat().st_mtime and last["rc"] == 0 and not last["timed_out"]

    def kill_background(self) -> int:
        """Kill every process group a shell call left running; the number of groups killed."""
        n = 0
        for g in list(self.groups):
            if _group_alive(g):
                kill_group(g)
                n += 1
            self.groups.discard(g)
        return n


def _has_traceback(path) -> bool:
    """A Python traceback in the stream file `path` (its last 64 KB); False when it cannot be read."""
    try:
        from cmbagent_lg.self_debug import final_run as _fr

        return "Traceback (most recent call last)" in _fr.read_stream(path, 65536)
    except (OSError, TypeError):
        return False


def _walk(base: Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def kill_group(pgid: int, grace: float = 2.0) -> None:
    """SIGTERM, then SIGKILL after `grace` seconds, to a process group. Never raises."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        end = time.time() + grace
        while time.time() < end:
            if not _group_alive(pgid):
                return
            time.sleep(0.05)


# ── the loop ─────────────────────────────────────────────────────────────


class _Transcript:
    """The loop's record, one JSON line per event, secrets redacted. A new loop starts its file afresh."""

    def __init__(self, path: Optional[Path]):
        self.path = path
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
            except OSError:
                pass

    def add(self, **rec) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a") as fh:
                fh.write(redact(json.dumps({"t": round(time.time(), 2), **rec}, default=str)) + "\n")
        except OSError:
            pass


def make_tools(box: Toolbox, transcript: _Transcript, notes: dict):
    """The six tools as LangChain tools, with `install` and the data pack's `pack_read` and `pack_search` when the run
    has them. Each call is counted, logged, refused when it repeats the two calls before it or when the tool-call
    budget is spent."""
    from langchain_core.tools import StructuredTool

    def wrap(name: str, fn: Callable) -> Callable:
        def run(**kwargs) -> str:
            key = name + json.dumps(kwargs, sort_keys=True, default=str)
            with box._lock:
                over = box.max_calls is not None and box.calls >= box.max_calls
                # Refused: the same call whose last two runs printed the same thing (a poll whose output
                # changes is not a repeat).
                last = box.recent[-(_REPEAT_LIMIT - 1):]
                repeat = len(last) == _REPEAT_LIMIT - 1 and all(k == key for k, _ in last) and len({h for _, h in last}) == 1
                if not over:
                    box.calls += 1
            if over:
                out = notes["budget_reached"].format(what="tool-call").strip()
            elif repeat:
                out = notes["repeated_call"].format(tool=name).strip()
                box.refusals += 1
            else:
                box.refusals = 0
                t0 = time.time()
                try:
                    out = redact(fn(**kwargs))
                except Exception as e:  # noqa: BLE001 - a tool never ends the loop
                    out = redact(f"Error: {type(e).__name__}: {e}")
                # The repeat check compares outputs without the path of their saved copy, which differs per call.
                same = hash(_SAVED_NOTE.sub("", out))
                # `shell` and `read` size their own results; any other result over the cap is cut here.
                if name not in ("shell", "read") and len(out.encode("utf-8", "replace")) > box.inline_bytes:
                    with box._lock:
                        box.n_cut += 1
                        where = box.outputs_dir / f"{name}_result_{box.n_cut:03d}.txt"
                    out, _ = truncate(out, where, max_bytes=box.inline_bytes)
                with box._lock:
                    box.tool_s += time.time() - t0
                    box.recent = (box.recent + [(key, same)])[-_REPEAT_LIMIT:]
            transcript.add(kind="tool", tool=name, args=json.loads(redact(json.dumps(kwargs, default=str))),
                           output=out[:4000])
            return out
        return run

    def shell(command: str, timeout_s: Optional[int] = None) -> str:
        """Run a bash command in the run directory and return its combined stdout and stderr, with the exit code
        when it is not 0. `timeout_s` overrides the default timeout (up to the maximum stated in the instructions);
        at the timeout the command and everything it started are killed."""

    def read(path: str, offset: int = 1, limit: int = MAX_LINES) -> str:
        """Read a text file (each line prefixed by its 1-based number as `<n>: `, which is not part of the file) or
        list a directory. `offset` is the first line, `limit` the number of lines (at most 2000 lines, and at most
        the output size stated in the instructions, per call; the page says where to continue)."""

    def write(path: str, content: str) -> str:
        """Create a file, or replace its whole content, inside the run directory. Prefer `edit` to change part of an
        existing file."""

    def edit(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        """Replace the exact text `old_string` with `new_string` in a file inside the run directory. `old_string`
        must occur exactly once, unless `replace_all` is true; copy it from the current file, indentation included,
        without the line-number prefix of `read`."""

    def grep(pattern: str, path: str = ".", include: Optional[str] = None) -> str:
        """Search file contents for a Python regular expression under `path` (a file or a directory, searched
        recursively; any path, installed packages included). `include` filters file names, e.g. "*.py". Returns
        `path:line: text` lines."""

    def glob(pattern: str, path: str = ".") -> str:
        """List the files under `path` that match a glob pattern, e.g. "**/*.py"."""

    def pack_read(id: str) -> str:
        """Return the text of an entry of the data pack, by its id in the pack's index."""

    def pack_search(query: str) -> str:
        """Find the entries of the data pack that best match a keyword query (over their titles, tags, when to read
        them and their text): ids, titles and a snippet of each, best first."""

    def install(packages: list[str]) -> str:
        """Install Python packages that are not installed (requirements such as `name` or `name==1.2`) from the
        package index into this run's package directory, which is importable from the shell and from the step's
        script. Dependencies the environment already satisfies are kept; the result lists what was installed."""

    tools = []
    named = (("shell", shell), ("read", read), ("write", write), ("edit", edit), ("grep", grep), ("glob", glob))
    if box.packages is not None:
        named += (("install", install),)
    if box.pack is not None:
        named += (("pack_read", pack_read), ("pack_search", pack_search))
    for name, sig in named:
        tools.append(StructuredTool.from_function(func=wrap(name, getattr(box, name)), name=name,
                                                  description=" ".join(sig.__doc__.split()),
                                                  args_schema=_schema_of(sig)))
    return tools


def _schema_of(fn: Callable):
    """A pydantic model of `fn`'s parameters (the tool's argument schema)."""
    import inspect
    from typing import get_type_hints

    from pydantic import create_model

    hints = get_type_hints(fn)
    fields = {}
    for name, prm in inspect.signature(fn).parameters.items():
        default = ... if prm.default is inspect.Parameter.empty else prm.default
        fields[name] = (hints.get(name, str), default)
    return create_model(fn.__name__ + "_args", **fields)


def loop_model(ctx, max_output: Optional[int]):
    """The engineer's chat model (the `coder` role) with the loop's output limit and reasoning budget
    (`reasoning_control`). The output limit is the client's own field: `max_tokens`, or a Gemini client's
    `max_output_tokens` (a Gemini engineer called directly ran without the loop's limit: replies of 16,351 tokens
    under a stated limit of 16,000)."""
    from cmbagent_lg.llms import chat_model

    base = chat_model(ctx.engineer_model, "coder")
    update = _output_limit_update(base, max_output)
    limit = int(max_output or getattr(base, "max_tokens", None) or getattr(base, "max_output_tokens", None) or 0)
    more, _how = reasoning_control(ctx, base, limit)
    update.update(more)
    return base.model_copy(update=update) if update else base


def _output_limit_update(base, max_output: Optional[int]) -> dict:
    """The client field that holds the output limit, set to `max_output`: `max_tokens`, or a Gemini client's
    `max_output_tokens`. {} without a limit, or for a client that has neither field."""
    if not max_output:
        return {}
    fields = getattr(type(base), "model_fields", {}) or {}
    if hasattr(base, "max_tokens") or "max_tokens" in fields:
        return {"max_tokens": int(max_output)}
    if "max_output_tokens" in fields:
        return {"max_output_tokens": int(max_output)}
    return {}


class LoopSettingsError(ValueError):
    """A setting no loop of the run can work with (a summary model that cannot be built). Raised by `run_loop`
    before its first model call; the engineer node lets it end the run with its message, where any other error of
    the loop's code fails one attempt."""


def summary_client(ctx, loop_client) -> tuple:
    """(client, record) of the compaction summary call.

    With neither `engineer_loop_summary_model` nor `engineer_loop_summary_max_output_tokens` the client is
    `loop_client` itself, so the summary is asked exactly as the loop's turns are (the entry, the coder's request
    fields, the loop's output limit and reasoning budget).

    `engineer_loop_summary_model`: a client built for that name with the `summariser` role (`llms.chat_model`), so
    with that entry's own `max_tokens`, `extra_body`, `no_thinking`, `timeout` and `max_retries`, its `thinking`
    fields for `summariser` (else for `coder`), and the registry client's own empty-answer retry. The loop's output
    limit and `engineer_loop_reasoning_budget` are the loop's turns' and do not reach it. A name that is neither an
    entry of the registry nor a model a provider serves by name, or a client that cannot be built (a key that is
    not there), raises `LoopSettingsError`.

    `engineer_loop_summary_max_output_tokens`: the output limit of that client, whichever it is. On the loop's own
    client the reasoning budget is capped again under this limit (`reasoning_control`), as it is under the loop's.

    The record: `model` (the summary's model as the transcript names it), `own` (a client of its own model),
    `max_output` (the output limit its requests carry, None when the client states none), `chosen` (a setting
    chose that limit: it then bounds the size the summary is asked for, `_summary_sizes`), `reasoning` (the
    reasoning budget the loop put on the summary call under that limit; None when it put none, as on a summary
    model, whose reasoning is its entry's matter), `fallback` (with a summary model: the client the summary would
    have without one, which is asked when the summary model's request fails, `_compaction_middleware`) and
    `notes`."""
    from cmbagent_lg.llms import chat_model, model_name_problem

    name = getattr(ctx, "engineer_loop_summary_model", None)
    limit = getattr(ctx, "engineer_loop_summary_max_output_tokens", None)
    notes: list = []
    # The loop's client under the summary's limit: the summary's client without a summary model, and with one the
    # client asked when that model's request fails (a note about it then belongs to no start record).
    mine, reasoning = _summary_limited(ctx, loop_client, limit, True, [] if name else notes)
    if not name:
        client, fallback = mine, None
    else:
        problem = model_name_problem(name)
        if problem:
            raise LoopSettingsError(f"engineer_loop_summary_model {name!r} {problem}")
        try:
            client = chat_model(name, "summariser")
        except Exception as e:  # noqa: BLE001 - whatever stops the client from being built, said once, at the start
            raise LoopSettingsError(f"engineer_loop_summary_model {name!r}: its client cannot be built "
                                    f"({type(e).__name__}: {' '.join(str(e).split())[:300]})") from e
        client, fallback, reasoning = _summary_limited(ctx, client, limit, False, notes)[0], mine, None
    own_limit = getattr(client, "max_tokens", None) or getattr(client, "max_output_tokens", None)
    return client, {"model": _named(name, client) if name else _model_name(ctx, loop_client), "own": bool(name),
                    "max_output": int(own_limit) if own_limit else None, "chosen": bool(name or limit),
                    "reasoning": reasoning, "fallback": fallback, "notes": notes}


def _summary_limited(ctx, client, limit: Optional[int], loop_fields: bool, notes: list) -> tuple:
    """(`client` with the summary's output limit `limit`, the reasoning budget that copy carries or None). Without
    a limit, `client` itself. `loop_fields`: the client is the loop's, so `engineer_loop_reasoning_budget` is its
    budget and is capped again under the lower limit. What cannot be applied is added to `notes`."""
    if not limit:
        return client, None
    update = _output_limit_update(client, limit)
    if not update:
        notes.append(f"engineer_loop_summary_max_output_tokens={int(limit)} is not applied: the summary's client "
                     f"({type(client).__name__}) has no output-limit field")
        return client, None
    reasoning = None
    if loop_fields:
        more, _how = reasoning_control(ctx, client, int(limit))
        update.update(more)
        asked = int(getattr(ctx, "engineer_loop_reasoning_budget", None) or 0)
        if more and asked > 0:
            thinking = more.get("thinking")
            reasoning = int(thinking["budget_tokens"]) if isinstance(thinking, dict) \
                else _budget_under(asked, int(limit))
            if reasoning < min(asked, _MIN_ANSWER_ROOM):
                notes.append(f"the summary call's reasoning budget is {reasoning} token(s), not "
                             f"engineer_loop_reasoning_budget={asked}: under its output limit of {int(limit)} a "
                             f"budget leaves the answer {_MIN_ANSWER_ROOM} tokens or a quarter of the limit")
    return client.model_copy(update=update), reasoning


# Request fields that hold a reasoning budget in an OpenAI-compatible server's `extra_body`: llama.cpp's, and the
# nested `reasoning.max_tokens` of gateways that take the unified reasoning parameter.
_BUDGET_KEYS = ("reasoning_budget_tokens", "reasoning_budget_message")


def _set_path(body: dict, path: str, value) -> dict:
    """`body` with the dotted `path` set to `value` (None: removed); nested dicts are copied, never shared."""
    keys = path.split(".")
    out = dict(body)
    node = out
    for k in keys[:-1]:
        nxt = node.get(k)
        nxt = dict(nxt) if isinstance(nxt, dict) else {}
        node[k] = nxt
        node = nxt
    if value is None:
        node.pop(keys[-1], None)
    else:
        node[keys[-1]] = value
    return out


# What a reasoning budget leaves for the answer under an output limit: this many tokens, or a quarter of the limit
# when that is more.
_MIN_ANSWER_ROOM = 1024


def _budget_under(budget: int, max_output: int) -> int:
    """A reasoning budget under an output limit: at most the limit less a quarter of it (less `_MIN_ANSWER_ROOM`
    when that is more), and at least 1 token."""
    return max(1, min(budget, max_output - max(_MIN_ANSWER_ROOM, max_output // 4)))


def reasoning_control(ctx, base, max_output: int = 0) -> tuple:
    """(client fields to update, what was done) for `engineer_loop_reasoning_budget` through the client's own
    thinking control. None: nothing changes. N > 0: the budget, at most the output limit less a quarter of it (at
    least 1024 tokens), so that a reply cannot spend the whole limit reasoning: an OpenAI-compatible server's
    `extra_body` gets it at the registry entry's `reasoning_budget_field` (a dotted path), else at a budget field the
    coder's request fields already carry (`reasoning.max_tokens`), else as `reasoning_budget_tokens`; a Gemini client
    gets `thinking_budget` (its `thinking_level` dropped: the API takes one or the other); an Anthropic client gets
    extended thinking with that `budget_tokens` (at least 1024, the API's minimum; temperature left to the API,
    which requires its default with thinking); OpenAI's own API has no token budget and is left as it is, said so.
    0: the budget fields an OpenAI-compatible request carries are removed (thinking bounded by the output limit
    only); other clients are left as they are."""
    budget = getattr(ctx, "engineer_loop_reasoning_budget", None)
    if budget is None:
        return {}, "none"
    budget = int(budget)
    if budget > 0 and max_output:
        budget = _budget_under(budget, max_output)
    kind = type(base).__name__
    fields = getattr(type(base), "model_fields", {}) or {}
    if "extra_body" in fields and (getattr(base, "openai_api_base", None) or getattr(base, "extra_body", None)):
        from cmbagent_lg.llms import endpoints

        try:
            entry = endpoints().get(getattr(ctx, "engineer_model", None) or "") or {}
        except Exception:  # noqa: BLE001 - a registry problem surfaces at the model call
            entry = {}
        body = dict(getattr(base, "extra_body", None) or {})
        named = entry.get("reasoning_budget_field")
        nested = isinstance(body.get("reasoning"), dict) and "max_tokens" in body["reasoning"]
        if budget <= 0:
            for k in _BUDGET_KEYS:
                body.pop(k, None)
            for path in filter(None, (named, "reasoning.max_tokens" if nested else None)):
                body = _set_path(body, path, None)
            return {"extra_body": body or None}, "budget fields removed"
        path = named or ("reasoning.max_tokens" if nested else "reasoning_budget_tokens")
        return {"extra_body": _set_path(body, path, budget)}, f"extra_body {path}={budget}"
    if "thinking_budget" in fields:
        if budget <= 0:
            return {}, "left as it is"
        return {"thinking_budget": budget, "thinking_level": None}, f"thinking_budget={budget}"
    if kind.startswith("ChatAnthropic") and "thinking" in fields:
        if budget <= 0:
            return {}, "left as it is"
        b = max(1024, budget)
        return {"thinking": {"type": "enabled", "budget_tokens": b}, "temperature": None}, f"thinking budget_tokens={b}"
    return {}, f"not applied: {kind} has no reasoning token budget"


def context_window(ctx, model: Optional[str] = None) -> int:
    """The context window of `model` (default: the engineer's): its registry entry's `context_tokens`; else, for a
    model outside the registry, `engineer_loop_context_tokens` when it was set to another value than its default,
    then the provider's window by family name (`llms.known_context_window`), then `engineer_loop_context_tokens`."""
    from cmbagent_lg.llms import endpoints, known_context_window

    name = model or getattr(ctx, "engineer_model", None) or ""
    try:
        e = endpoints().get(name) or {}
    except Exception:  # noqa: BLE001 - a registry problem surfaces at the model call, not here
        e = {}
    if e.get("context_tokens"):
        return int(e["context_tokens"])
    setting = getattr(ctx, "engineer_loop_context_tokens", None) or DEFAULT_CONTEXT_TOKENS
    if int(setting) != DEFAULT_CONTEXT_TOKENS:
        return int(setting)
    try:
        known = None if e else known_context_window(name or _default_model())
    except Exception:  # noqa: BLE001
        known = None
    return int(known or setting)


def _default_model() -> str:
    from cmbagent_lg.llms import _DEFAULT_MODEL

    return _DEFAULT_MODEL


def estimate_tokens(messages) -> int:
    """A conservative token count of messages (3 characters a token: code and numbers are denser than prose)."""
    from langchain_core.messages.utils import count_tokens_approximately

    return count_tokens_approximately(messages, chars_per_token=3.0)


# What a cache read costs the loop's token budget, per token, when the run context does not say
# (`engineer_loop_cache_read_weight`): the providers bill a cached input token at about a tenth of an uncached one.
CACHE_READ_WEIGHT = 0.1


TOKEN_SPLIT_KEYS = ("input", "fresh_input", "cache_read", "output", "reasoning")


def usage_split(usage: Optional[dict]) -> dict:
    """One call's tokens as the provider reported them, split: `input` (the whole prompt), `fresh_input` (the part
    not read from the provider's cache), `cache_read`, `output` (reasoning included, as providers count it) and
    `reasoning` (the part of `output` spent reasoning, 0 when the provider does not say)."""
    usage = usage or {}
    inp, out = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    cached = max(0, min(int(((usage.get("input_token_details") or {}).get("cache_read")) or 0), inp))
    reasoning = int(((usage.get("output_token_details") or {}).get("reasoning")) or 0)
    return {"input": inp, "fresh_input": inp - cached, "cache_read": cached, "output": out, "reasoning": reasoning}


def count_usage(stats: dict, usage: Optional[dict], weight: float) -> dict:
    """Add one call's usage to the loop's counts and return its split (`usage_split`): `tokens`, input plus output
    as reported; `cache_read_tokens`; `token_split`, the sums of the split over every call of the loop (compaction
    summaries and the closing account included); `budget_tokens`, what the token budget is charged, in which a
    prompt token read from the provider's cache counts `weight` of an uncached one, so the budget measures the work
    a loop asks for rather than how often its prompt is resent (a loop of 73 calls on a 70k-token prompt reported
    6M tokens, 95 % of them cache reads)."""
    split = usage_split(usage)
    stats["tokens"] += split["input"] + split["output"]
    stats["cache_read_tokens"] = stats.get("cache_read_tokens", 0) + split["cache_read"]
    total = stats.setdefault("token_split", dict.fromkeys(TOKEN_SPLIT_KEYS, 0))
    for k in TOKEN_SPLIT_KEYS:
        total[k] += split[k]
    stats["budget_tokens"] = stats.get("budget_tokens", 0) + split["fresh_input"] + \
        int(round(weight * split["cache_read"])) + split["output"]
    return split


def _control_middleware(box: Toolbox, transcript: _Transcript, notes: dict, limits: dict, stats: dict):
    """Budgets, the output-limit continuation, unparsable tool calls and the stop checks, as one middleware."""
    from langchain.agents.middleware import AgentMiddleware, hook_config
    from langchain_core.messages import AIMessage, HumanMessage

    class LoopControl(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime) -> dict[str, Any] | None:
            stats["model_t0"] = time.time()
            why = None
            if box.calls >= limits["tool_calls"]:
                why = "tool-call"
            elif time.time() >= limits["deadline"]:
                why = "wall-time"
            elif stats["budget_tokens"] >= limits["tokens"]:
                why = "token"
            elif stats["model_calls"] + stats["summary_calls"] >= limits["model_calls"]:
                why = "model-call"
            elif box.refusals >= _MAX_REPEAT_REFUSALS:
                why = "repeated-call"
            if why:
                stats["stop"] = f"{why} budget"
                transcript.add(kind="stop", reason=stats["stop"])
                return {"jump_to": "end"}
            reserve = _reserve_check(box, transcript, notes, limits, stats)
            if reserve is not None:
                return reserve
            if not stats["nudged_half"] and not box.script.exists() and _half_spent(box, limits, stats):
                # Three loops of a benchmark pilot ended on their 90-minute wall budget without any script: past
                # half the budget, the model is told once to write and run it now.
                stats["nudged_half"] = True
                transcript.add(kind="reminder", reason="half the budget spent without the step's script")
                return {"messages": [HumanMessage(notes["half_budget_no_script"].format(
                    script_path=box.script_rel).strip())]}
            return None

        @hook_config(can_jump_to=["model", "end"])
        def after_model(self, state, runtime) -> dict[str, Any] | None:
            if stats.get("model_t0") is not None:
                stats["model_s"] += time.time() - stats["model_t0"]
                stats["model_t0"] = None
            msg = state["messages"][-1]
            if not isinstance(msg, AIMessage):
                return None
            stats["model_calls"] += 1
            usage = msg.usage_metadata or {}
            split = count_usage(stats, usage, limits["cache_weight"])
            stats["output_tokens"] += int(usage.get("output_tokens") or 0)
            meta = msg.response_metadata or {}
            finish = meta.get("finish_reason") or meta.get("stop_reason")
            if str(finish).lower() in ("length", "max_tokens"):
                finish = "length"         # the output limit, as OpenAI-compatible, Anthropic and Gemini name it
            transcript.add(kind="model", text=msg.text[:8000], tool_calls=[
                {"name": c["name"], "args": c["args"]} for c in msg.tool_calls], finish=finish, usage=usage, split=split,
                invalid=[str(c.get("error"))[:300] for c in (msg.invalid_tool_calls or [])])
            if finish == "length":
                stats["length_cuts"] += 1
                if stats["length_cuts"] > _MAX_LENGTH_CONTINUATIONS:
                    stats["stop"] = "output limit, repeatedly"
                    return {"jump_to": "end"}
                return {"messages": [AIMessage(content=msg.content, id=msg.id),
                                     HumanMessage(notes["continue_after_output_limit"].strip())],
                        "jump_to": "model"}
            if msg.invalid_tool_calls and not msg.tool_calls:
                stats["bad_calls"] += 1
                if stats["bad_calls"] <= _MAX_BAD_CALL_NOTES:
                    errs = "; ".join(str(c.get("error") or c.get("name"))[:200] for c in msg.invalid_tool_calls)
                    return {"messages": [AIMessage(content=msg.content, id=msg.id), HumanMessage(
                        f"Your tool call could not be parsed ({errs}). Send it again with valid JSON arguments.")],
                        "jump_to": "model"}
            if msg.tool_calls:
                return None
            # A reply without a tool call: the model says the step is done.
            if not box.script.exists() and not stats["nudged_missing"]:
                stats["nudged_missing"] = True
                return {"messages": [HumanMessage(notes["missing_script"].format(
                    script_path=box.script_rel).strip())], "jump_to": "model"}
            if box.script.exists():
                back = _final_run_check(box, transcript, notes, limits, stats)
                if back is not None:
                    return back
            stats["stop"] = stats["stop"] or "done"
            return None

    return LoopControl()


_RESERVE_NOTICE_S = 300          # seconds before the final run's reserve at which the model is told to make it


def _reserve_check(box: Toolbox, transcript: _Transcript, notes: dict, limits: dict, stats: dict):
    """The wall budget's reserve for the step's final run (`Toolbox.final_run_reserve`), checked before each model
    call while the script exists and has no current successful final run: within `_RESERVE_NOTICE_S` (or a tenth of
    the budget, if more) of the reserve the model is told once to make its final run now; at the reserve the loop
    stops calling the model and runs the script itself (`run_loop`), so the step does not end on its wall budget
    with the run that would have been its final run cut short. Four loops of a benchmark ended so, and the executor
    then ran the script once more."""
    from langchain_core.messages import HumanMessage

    if not box.wall_budget or not box.script.exists():
        return None
    left = limits["deadline"] - time.time()
    reserve = box.final_run_reserve()
    notice = min(max(_RESERVE_NOTICE_S, 0.1 * box.wall_budget), 0.25 * box.wall_budget)
    if left > reserve + notice:
        return None
    if box.final_runs and box.final_run_state()[0] == "ok":
        return None
    if left <= reserve:
        stats["stop"] = "wall-time reserve"
        transcript.add(kind="stop", reason=stats["stop"], left_s=round(left), reserve_s=round(reserve),
                       expected_run_s=round(box.expected_run_s()))
        return {"jump_to": "end"}
    if stats.get("reserve_noted"):
        return None
    stats["reserve_noted"] = True
    transcript.add(kind="reminder", reason="the final run's reserve is near", left_s=round(left),
                   reserve_s=round(reserve), expected_run_s=round(box.expected_run_s()))
    return {"messages": [HumanMessage(notes["final_run_reserve"].format(
        script_path=box.script_rel, left_min=max(1, int(left // 60)), expected_s=int(box.expected_run_s()),
        reserve_min=max(1, int(reserve // 60)), timeout_s=int(box.shell_timeout_max)).strip())]}


def _half_spent(box: Toolbox, limits: dict, stats: dict) -> bool:
    """Half of the loop's wall time, tool calls or tokens is used."""
    wall = limits["deadline"] - limits["start"]
    return (time.time() - limits["start"] >= 0.5 * wall or box.calls >= 0.5 * limits["tool_calls"]
            or stats["budget_tokens"] >= 0.5 * limits["tokens"])


class _SummaryFailed(Exception):
    pass


def _script_message(script: Optional[Path], script_rel: str, note: str, room: int, ratio: float):
    """(message or None, why) for the step's script re-attached after a compaction: its current text verbatim when
    it exists and its estimated tokens (scaled by the observed `ratio`) fit in `room`."""
    from langchain_core.messages import HumanMessage

    if script is None or not _is_regular(script):
        return None, "no script yet"
    try:
        code = redact(script.read_text(errors="replace"))
    except OSError as e:
        return None, f"not readable: {e}"
    msg = HumanMessage(note.format(script_path=script_rel, n_lines=code.count("\n") + 1, code=code.rstrip()).strip())
    need = int(ratio * estimate_tokens([msg]))
    if need > room:
        return None, f"does not fit ({need} tokens, room {max(room, 0)})"
    return msg, f"attached ({need} tokens)"


def _compaction_middleware(model, sizes: dict, system_tokens: int, summary_prompt: str, dropped_note: str,
                           transcript: _Transcript, stats: dict, outputs_dir: Optional[Path] = None,
                           box: Optional["Toolbox"] = None, script_note: str = "",
                           summary_model: Optional[str] = None, fallback=None,
                           fallback_model: Optional[str] = None):
    """Compaction: LangChain's `SummarizationMiddleware` (its cutoff that keeps tool calls with their results, its
    summary message) with the loop's own rule for when and how far it compacts.

    - Size (`size`): the estimate of the conversation (`estimate_tokens`, system prompt excluded, as the thresholds
      of `compaction_sizes`), or, when larger, what the provider reported for the latest call made since the last
      compaction, compared like with like: that call's prompt (`input_tokens`, which includes the system prompt, not
      its output) plus the estimate of what was added after it, scaled by the ratio of reported to estimated tokens
      that call showed, less the system prompt. The estimate counts 3 characters a token; printed numbers can be 1-2,
      and without the reported size a conversation overflowed the window under the estimated trigger. Usage
      reported before the last compaction is never read again: comparing the provider-reported total of a
      pre-compaction call (system prompt and output included) with a conversation-only trigger is what made the base
      middleware compact again on nearly every turn (a benchmark pilot: 1,134 of 1,335 loop calls).
    - It runs when the size reaches `trigger`, and never on two model calls in a row unless it has reached `hard`,
      past which the next call would not fit the window.
    - It keeps the last `keep` tokens (divided by the observed ratio) and a summary asked to stay under, and cut at,
      `summary_cap`; tool results in the kept part are cut to their head and tail when the kept part is still above
      1.25 times its share, so a compaction ends near half the trigger.
    - A failed summary call is not retried for `_SUMMARY_RETRY_AFTER` calls. Below `hard` the conversation is kept as
      it is; at or above it the oldest turns are dropped instead, with a note naming the transcript, so the next call
      fits.
    - Its time and its summary call's tokens count in the loop's budgets (failed calls included); each compaction,
      failure and drop is written to the transcript when it happens, with the size before and after.
    - `model` is the summary's client (`summary_client`: the loop's own unless a setting gives the summary another)
      and `summary_model` its name for the records. The call goes through `llms.invoke_recorded`, so when the
      client's empty-answer retry fires, both replies are counted (tokens in the budget and in
      `compaction_tokens`) and recorded. The compaction record says, for a summary call that got a reply:
      `summary_model`, `summary_finish` (why the last reply ended, as the provider reported it),
      `summary_cut_at_output_limit` (it ended at the output limit: when it has text the text is used, with the note
      below, since asking again would cost another whole call), `summary_cut_at_cap` (its text was longer than the
      size asked for and cut there), `summary_retry` (the empty-answer retry fired) and `summary_requests` (per
      request: `tokens`, the split of `usage_split`; `seconds`; `finish`; `retry`).
    - A summary that was cut, at the size asked for or at the output limit, ends with "[summary cut at its size
      limit]", so its reader knows that it stops short.
    - `fallback` (with a summary model: the loop's client under the summary's output limit, named
      `fallback_model`): a request of the summary model that raises before any reply (no route for its id, a key
      or a field the server refuses, a timeout) is made again by `fallback`, so a summary model that cannot be
      reached costs a loop a failed request and not its history. After `_SUMMARY_MODEL_FAILURES` such requests in a
      row the rest of the loop's summaries go to `fallback` directly. The compaction record then names the model
      that answered in `summary_model` and carries `summary_fallback`: `from` (the summary model), `error` (what
      its request raised), `seconds` (what that request took) and `asked` (False once it is no longer asked). An
      empty reply, or a retry that raises after one, is a failed summary as on the loop's client.
    - After a summary or a drop, the step's script is attached verbatim (`box.script`, `script_note`) when it leaves
      the conversation under `_ATTACH_SHARE` of the trigger, and the pages the model had read are forgotten
      (`Toolbox.forget_reads`), so that the loop does not spend its next calls reading the script back.
    """
    from langchain.agents.middleware import SummarizationMiddleware
    from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
    from langgraph.graph.message import REMOVE_ALL_MESSAGES

    trigger, keep, hard, summary_cap = sizes["trigger"], sizes["keep"], sizes["hard"], sizes["summary_cap"]
    made: dict = {}                # what the latest summary call adds to its compaction record (`_create_summary`)

    def shrink(kept: list, budget: int) -> list:
        total = estimate_tokens(kept)
        tools = [k for k, m in enumerate(kept) if isinstance(m, ToolMessage)]
        if total <= budget or not tools:
            return kept
        rest = total - sum(estimate_tokens([kept[k]]) for k in tools)
        per = max(300, (budget - rest) // len(tools))
        out = list(kept)
        for k in tools:
            m = kept[k]
            if estimate_tokens([m]) > per:
                text = str(m.content)
                # Where the whole output is: the copy the tool saved, else one saved now.
                saved = _SAVED_NOTE.search(text)
                where = saved.group(0)[len("full output saved to "):].rstrip(".;]") if saved else None
                if where is None and outputs_dir is not None:
                    stats["shrunk"] += 1
                    path = Path(outputs_dir) / f"compacted_result_{stats['shrunk']:03d}.txt"
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(text, errors="replace")
                        where = str(path)
                    except OSError:
                        where = None
                cut, _ = truncate(text, None, max_bytes=3 * per)
                note = "[cut at compaction to fit the context" + (f"; full output in {where}]" if where else "]")
                out[k] = ToolMessage(content=cut + "\n" + note, tool_call_id=m.tool_call_id, name=m.name, id=m.id)
        return out

    def ask(client, name: Optional[str], prompt: str, own: bool) -> tuple:
        """One summary call on `client`, the model named `name`: (reply, what it raised, whether a reply was
        received). Every reply received is counted, the empty one an empty-answer retry replaced included (it spent
        a whole call's tokens and time), and the first one also when the retry raised. `own`: the client is the
        summary's own model (`tokens_by_model` then counts its tokens under that model)."""
        from cmbagent_lg.llms import cut_at_output_limit, finish_reason, invoke_recorded

        calls: list = []
        reply, failure = None, None
        try:
            reply = invoke_recorded(client, prompt, calls, config={"metadata": {"lc_source": "summarization"}})
        except Exception as e:  # noqa: BLE001 - handled by the caller, after the replies received are counted
            failure = e
        requests = []
        for c in calls:
            split = count_usage(stats, getattr(c["reply"], "usage_metadata", None) or {}, stats["cache_weight"])
            stats["compaction_tokens"] += split["input"] + split["output"]
            for key in ("summary_token_split",) + (("summary_model_token_split",) if own else ()):
                total = stats.setdefault(key, dict.fromkeys(TOKEN_SPLIT_KEYS, 0))
                for k in TOKEN_SPLIT_KEYS:
                    total[k] += split[k]
            requests.append({"tokens": split, "seconds": round(c["seconds"], 1),
                             "finish": finish_reason(c["reply"]), "retry": bool(c["retry"])})
        if calls:
            stats["summary_calls"] += 1
            # A reply and then an error: the empty-answer retry was made and raised.
            retried = any(c["retry"] for c in calls) or failure is not None
            stats["summary_retries"] = stats.get("summary_retries", 0) + int(retried)
            made.update(summary_model=name, summary_finish=requests[-1]["finish"],
                        summary_cut_at_output_limit=cut_at_output_limit(calls[-1]["reply"]),
                        summary_cut_at_cap=False, summary_retry=retried, summary_requests=requests)
        return reply, failure, bool(calls)

    class LoopCompaction(SummarizationMiddleware):
        def size(self, messages) -> tuple:
            est = estimate_tokens(messages)
            ratio = stats["ratio"]
            for k in range(len(messages) - 1, -1, -1):
                m = messages[k]
                reported = (getattr(m, "usage_metadata", None) or {}).get("input_tokens") \
                    if isinstance(m, AIMessage) else None
                if reported and m.id not in stats["stale_usage"]:
                    # The conversation's share of the reported prompt against its estimate; the system prompt is
                    # prose, which the estimate does not under-count.
                    then = estimate_tokens(messages[:k])
                    if then >= 2000:
                        ratio = stats["ratio"] = min(4.0, max(1.0, (reported - system_tokens) / then))
                    real = reported - system_tokens + ratio * estimate_tokens(messages[k:])
                    return max(est, int(real)), ratio
            return est, ratio

        def _create_summary(self, messages_to_summarize) -> str:
            from langchain_core.messages.utils import get_buffer_string

            from cmbagent_lg.context import LOOP_SUMMARY_MIN_TOKENS
            from cmbagent_lg.llms import cut_at_output_limit

            cap = max(LOOP_SUMMARY_MIN_TOKENS, int(summary_cap / stats["ratio"]))
            prompt = self.summary_prompt.format(messages=get_buffer_string(messages_to_summarize),
                                                max_words=int(cap * 0.6)).rstrip()
            if fallback is None:
                reply, failure, _ = ask(self.model, summary_model, prompt, False)
            elif stats.get("summary_model_failures", 0) >= _SUMMARY_MODEL_FAILURES:
                made.update(summary_fallback={"from": summary_model, "error": stats.get("summary_model_error"),
                                              "seconds": 0.0, "asked": False})
                stats["summary_fallbacks"] = stats.get("summary_fallbacks", 0) + 1
                reply, failure, _ = ask(fallback, fallback_model, prompt, False)
            else:
                t0 = time.monotonic()
                reply, failure, replied = ask(self.model, summary_model, prompt, True)
                if failure is None or replied:
                    stats["summary_model_failures"] = 0
                else:
                    # The summary model's request raised before any reply: the loop's client is asked instead.
                    error = f"{type(failure).__name__}: {' '.join(str(failure).split())[:300]}"
                    n = stats["summary_model_failures"] = stats.get("summary_model_failures", 0) + 1
                    stats["summary_model_error"] = error
                    stats["summary_fallbacks"] = stats.get("summary_fallbacks", 0) + 1
                    made.update(summary_fallback={"from": summary_model, "error": error,
                                                  "seconds": round(time.monotonic() - t0, 1), "asked": True})
                    print(f"[engineer_loop] the summary model {summary_model} failed ({error}); this summary is "
                          f"asked of {fallback_model}"
                          + (f", and so are the rest of this loop's ({n} failures in a row)"
                             if n >= _SUMMARY_MODEL_FAILURES else ""), file=sys.stderr, flush=True)
                    reply, failure, _ = ask(fallback, fallback_model, prompt, False)
            if failure is not None:
                raise _SummaryFailed(f"{type(failure).__name__}: {str(failure)[:300]}") from failure
            text = (reply.text or "").strip()
            if not text:
                raise _SummaryFailed("the summary call returned no text")
            over, cut = estimate_tokens([text]) > cap, cut_at_output_limit(reply)
            if over:
                text = text[: cap * 3]
            if cut:
                stats["summary_output_cuts"] = stats.get("summary_output_cuts", 0) + 1
            made.update(summary_cut_at_cap=over)
            if over or cut:
                text += "\n[summary cut at its size limit]"
            return text

        def before_model(self, state, runtime):
            messages = state["messages"]
            if not messages:
                return None
            self._ensure_message_ids(messages)
            size, ratio = self.size(messages)
            if size < trigger:
                return None
            calls = stats["model_calls"]
            last = stats["last_compaction_at"]
            if last is not None and calls - last < 2 and size < hard:
                stats["compactions_deferred"] += 1
                return None
            keep_now = max(800, int(keep / ratio))
            self.keep = ("tokens", keep_now)
            cutoff = self._determine_cutoff_index(messages)
            if cutoff <= 0:
                return None
            old, kept = messages[:cutoff], shrink(messages[cutoff:], int(1.25 * keep_now))
            t0 = time.time()
            failed = stats["summary_failed_at"]
            summary, error = None, None
            made.clear()
            # A failed summary waits `_SUMMARY_RETRY_AFTER` calls, except that before the oldest turns are dropped
            # (at `hard`) it gets one more try, so one transient failure never costs the history.
            waiting = failed is not None and calls - failed < _SUMMARY_RETRY_AFTER
            if waiting and not (size >= hard and stats["summary_failures_in_row"] < 2):
                error = f"the summary failed {calls - failed} call(s) ago; not retried yet"
            else:
                try:
                    summary = self._create_summary(old)
                    stats["summary_failures_in_row"] = 0
                except _SummaryFailed as e:
                    error = str(e)
                    stats["summary_failed_at"] = calls
                    stats["compactions_failed"] += 1
                    stats["summary_failures_in_row"] += 1
            dt = time.time() - t0
            stats["compaction_s"] += dt
            if summary is None and size < hard:
                stats["last_compaction_at"] = calls
                transcript.add(kind="compaction", at_model_call=calls + 1, error=error, tokens_before=size,
                               action="conversation kept", seconds=round(dt, 1), **made)
                return None
            if summary is None:
                new = [HumanMessage(dropped_note.format(n=len(old), transcript=transcript.path,
                                                        outputs=outputs_dir or "the step's loop outputs").strip())]
                stats["dropped"] += 1
                action = "oldest turns dropped"
            else:
                new = self._build_new_messages(summary)
                stats["compactions"] += 1
                action = "summarised"
            attached = None
            if box is not None and script_note:
                room = int(_ATTACH_SHARE * trigger) - int(ratio * estimate_tokens(new + kept))
                msg, attached = _script_message(box.script, box.script_rel, script_note, room, ratio)
                if msg is not None:
                    new = new + [msg]
                box.forget_reads()
            new = new + kept
            stats["last_compaction_at"] = calls
            stats["stale_usage"].update(m.id for m in messages if isinstance(m, AIMessage))
            after = estimate_tokens(new)
            transcript.add(kind="compaction", at_model_call=calls + 1, action=action, error=error,
                           tokens_before=size, tokens_after=int(after * ratio), ratio=round(ratio, 2),
                           trigger=trigger, hard=hard, seconds=round(dt, 1), messages_before=len(messages),
                           messages_after=len(new), script=attached, summary=(summary or "")[:6000], **made)
            return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *new]}

    return LoopCompaction(model, trigger=("tokens", trigger), keep=("tokens", keep), token_counter=estimate_tokens,
                          summary_prompt=summary_prompt, trim_tokens_to_summarize=None)


def inline_cap_bytes(ctx, system_prompt: str) -> int:
    """Bytes of one tool result kept inline: what compaction keeps at half, or 15 % of its trigger if more, between
    4 KB and `MAX_BYTES`; so one result cannot fill the part a compaction keeps on a small window, and a large window
    is not paged in small pieces. Computed from the run's context and the system prompt, the same way by the engineer
    node (for the number the prompt states) and by `run_loop`."""
    from langchain_core.messages import HumanMessage

    sizes = compaction_sizes(context_window(ctx), getattr(ctx, "engineer_loop_max_output_tokens", None) or 16000,
                             estimate_tokens([HumanMessage(system_prompt)]),
                             int(getattr(ctx, "engineer_loop_compact_at_tokens", 90000)))
    return int(max(4096, min(MAX_BYTES, 3 * max(sizes["keep"] // 2, int(0.15 * sizes["trigger"])))))


def compaction_sizes(window: int, max_output: Optional[int], system_tokens: int, compact_at: int,
                     summary_cap_tokens: Optional[int] = None) -> dict:
    """The compaction thresholds, in estimated tokens of the conversation (the system prompt excluded):
    `hard`, past which the next call would not fit the window with its output limit; `trigger`, 85 % of that or
    `compact_at` less the system prompt, whichever is lower, but never below half of `compact_at` while the window
    allows it; `keep`, the recent part kept verbatim (30 % of `trigger`, at most 12000); `summary_cap` (15 % of
    `trigger`, and at most `summary_cap_tokens` when one is given). A compaction thus ends at about half the
    trigger, or lower with a bounded summary.

    `summary_cap` is the one size the summary reads: the words its prompt asks for (0.6 a token), where its text is
    cut (3 characters a token), and the number in the loop's start record. `hard`, `trigger` and `keep` do not
    depend on `summary_cap_tokens`, so a larger `compact_at` with a bound makes compactions rarer and each summary
    no longer.

    The floor: the system prompt grows with the run (the accounts and summaries of earlier steps), and `compact_at`
    less it left a late step of a fleet run 19k tokens of conversation, less than its own 977-line script; the loop
    read the script in pages, compacted every four or five calls, read it again, and spent three attempts (18M
    tokens) without running it once."""
    hard = max(2000, window - int(max_output or 16000) - system_tokens - 1000)
    conversation = max(int(compact_at) - system_tokens, int(compact_at) // 2)
    trigger = max(min(4000, hard), min(int(0.85 * hard), conversation))
    keep = max(1000, min(12000, int(0.30 * trigger)))
    summary_cap = max(800, int(0.15 * trigger))
    if summary_cap_tokens:
        summary_cap = min(summary_cap, int(summary_cap_tokens))
    return {"hard": hard, "trigger": trigger, "keep": keep, "summary_cap": summary_cap}


def _final_run_check(box: Toolbox, transcript: _Transcript, notes: dict, limits: dict, stats: dict):
    """The stop rule for a reply without a tool call when the script exists: the step is done when the last final
    run (the script run as the engine runs it) exited 0 and nothing changed since. Otherwise the model is sent back
    (at most `_MAX_FINAL_RUN_TURNS` times): after a failed final run that is still current, with a note; else the
    loop runs the script itself, within the remaining wall budget and the step's execution timeout, and shows the
    model the result. None ends the loop."""
    from langchain_core.messages import HumanMessage

    from cmbagent_lg.self_debug import final_run as _fr

    state, rec, why = box.final_run_state()
    if state == "ok":
        silent = box.silent_entry_point(rec)
        if not silent or stats.get("sent_back_silent") == rec.get("record_sha256") \
                or stats["final_run_turns"] >= _MAX_FINAL_RUN_TURNS:
            return None
        # Exit 0 with no output because the script's entry point is never called: the step would deliver nothing.
        stats["sent_back_silent"] = rec.get("record_sha256")
        stats["final_run_turns"] += 1
        transcript.add(kind="final_run", action="sent back: the entry point is never called", why=silent)
        return {"messages": [HumanMessage(silent)], "jump_to": "model"}
    if stats["final_run_turns"] >= _MAX_FINAL_RUN_TURNS:
        transcript.add(kind="final_run", action="ended without a successful final run", state=state, why=why)
        return None
    if state == "failed":
        if stats.get("sent_back_for") == rec.get("record_sha256"):
            # Sent back once for this very run and nothing changed: the reply is the model's account of why the
            # step cannot be done, not a slip.
            transcript.add(kind="final_run", action="ended: the model kept its reply after a failed run", why=why)
            return None
        stats["sent_back_for"] = rec.get("record_sha256")
        stats["final_run_turns"] += 1
        transcript.add(kind="final_run", action="sent back", state=state, why=why)
        return {"messages": [HumanMessage(notes["final_run_failed"].format(
            script_path=box.script_rel, returncode=rec["returncode"],
            timed_out=" (timed out)" if rec["timed_out"] else "").strip())], "jump_to": "model"}
    left = limits["deadline"] - time.time()
    # A run of this loop that took longer than what is left (or was stopped at a timeout that long) says the script
    # would not finish: it is not started, rather than killed at the budget with its outputs half-written.
    needs = max([float(r.get("wall_s") or 0.0) for r in box.final_runs] + [0.0])
    if left < _MIN_FINAL_RUN_S or needs > left:
        transcript.add(kind="final_run", action="not run: the wall budget left is shorter than the script needs",
                       state=state, why=why, left_s=round(left), needs_s=round(needs))
        return None
    stats["final_run_turns"] += 1
    t0 = time.time()
    rec = box.final_run(min(float(box.shell_timeout_max), left), by="loop")
    stats["final_run_s"] += time.time() - t0
    transcript.add(kind="final_run", action="run by the loop", before=state, why=why, **(_fr.summary(rec) or {}))
    ok = _fr.succeeded(rec)
    print(f"[engineer_loop] step {box.step_number} attempt {box.attempt}: the model ended without a current "
          f"successful final run ({why}); the loop ran {box.script_rel}: exit {rec['returncode']}"
          f"{' (timed out)' if rec['timed_out'] else ''}, {rec['wall_s']:.0f} s", file=sys.stderr, flush=True)
    if time.time() >= limits["deadline"]:
        return None
    nxt = notes["final_run_ok_next" if ok else "final_run_fix_next"]
    return {"messages": [HumanMessage(notes["final_run_by_loop"].format(
        script_path=box.script_rel, why=why, output=box.final_run_text(rec),
        next=nxt.format(script_path=box.script_rel).strip()).strip())], "jump_to": "model"}


def _reserve_final_run(box: Toolbox, transcript: _Transcript, limits: dict, stats: dict) -> None:
    """The final run the loop makes when it stopped the model at the wall budget's reserve, within the time left
    and the step's execution timeout."""
    from cmbagent_lg.self_debug import final_run as _fr

    left = limits["deadline"] - time.time()
    if left < _MIN_FINAL_RUN_S:
        transcript.add(kind="final_run", action="not run: no time left at the reserve", left_s=round(left))
        return
    t0 = time.time()
    rec = box.final_run(min(float(box.shell_timeout_max), left), by="loop")
    stats["final_run_s"] += time.time() - t0
    transcript.add(kind="final_run", action="run by the loop at the wall budget's reserve", **(_fr.summary(rec) or {}))
    print(f"[engineer_loop] step {box.step_number} attempt {box.attempt}: stopped at the final run's reserve; the "
          f"loop ran {box.script_rel}: exit {rec['returncode']}{' (timed out)' if rec['timed_out'] else ''}, "
          f"{rec['wall_s']:.0f} s", file=sys.stderr, flush=True)


_ENGINE_DIRS = {"codebase", "logs", "planning", "reports", "chats", ".git", "__pycache__", PACKAGE_DIR_NAME}
_TREE_MAX_FILES = 50_000


def file_states(root) -> dict:
    """{relative path: (mtime_ns, size)} of the run directory's files outside the engine's own directories."""
    root = Path(root)
    out: dict = {}
    for dirpath, dirnames, filenames in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        if rel.parts and rel.parts[0] in _ENGINE_DIRS:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not (not rel.parts and d in _ENGINE_DIRS)]
        for f in filenames:
            p = Path(dirpath) / f
            try:
                st = p.stat()
            except OSError:
                continue
            out[str(p.relative_to(root))] = (st.st_mtime_ns, st.st_size)
            if len(out) >= _TREE_MAX_FILES:
                return out
    return out


def _wrap_up(model, system_prompt: str, messages: list, note: str, stats: dict, transcript: _Transcript) -> str:
    """The model's account of a loop a budget ended: one call with no tools. "" when it fails."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    msgs = list(messages)
    if msgs and isinstance(msgs[-1], AIMessage) and msgs[-1].tool_calls:
        msgs = msgs[:-1]          # a reply whose tool calls were not run
    try:
        reply = model.invoke([SystemMessage(system_prompt), *msgs, HumanMessage(note.strip())])
    except Exception as e:  # noqa: BLE001 - the account is a courtesy to the next attempt
        transcript.add(kind="wrap_up", error=f"{type(e).__name__}: {str(e)[:300]}")
        return ""
    stats["model_calls"] += 1
    count_usage(stats, getattr(reply, "usage_metadata", None), stats["cache_weight"])
    text = (reply.text or "").strip()
    transcript.add(kind="wrap_up", text=text[:8000])
    return text


def _reasoning_note(ctx, model, out_limit) -> str:
    """What `reasoning_control` does for this loop's model, for the transcript; never raises."""
    try:
        return reasoning_control(ctx, model, int(out_limit or 0))[1]
    except Exception as e:  # noqa: BLE001
        return f"unknown ({type(e).__name__})"


def _model_name(ctx, model) -> str:
    """The engineer model's configured name, with the id its client sends when that differs."""
    name = getattr(ctx, "engineer_model", None)
    if not name:
        from cmbagent_lg.llms import _DEFAULT_MODEL
        name = _DEFAULT_MODEL
    return _named(name, model)


def _named(name: str, client) -> str:
    """A model's configured name, with the id its client sends when that differs."""
    sent = getattr(client, "model_name", None) or getattr(client, "model", None)
    return name if not isinstance(sent, str) or sent in (name, f"models/{name}") else f"{name} ({sent})"


def _summary_sizes(ctx, summary: dict, window: int, out_limit, system_tokens: int, compact_at: int) -> dict:
    """`compaction_sizes` for a loop whose summary call is `summary` (the record of `summary_client`), with what
    was decided added to the record's notes.

    The size the summary is asked for is at most `engineer_loop_summary_cap_tokens`, and at most what its request
    can return when a setting chose the request's output limit (`engineer_loop_summary_max_output_tokens`, or the
    `max_tokens` of `engineer_loop_summary_model`'s entry): that limit, less the reasoning budget the loop put on
    the call (`engineer_loop_reasoning_budget` on the loop's own client), since a reply that uses its budget has
    only the rest for the summary. A summary asked for more would be cut at the limit. The reasoning a summary
    model's entry allows is not known here, and the note says so. A loop with none of the summary settings is asked
    as before, whatever its output limit.

    A note also says when the window of the summary's client, less the output limit a summary setting gave the
    request, is under the compaction trigger: the request holds the part of the conversation being summarised."""
    from cmbagent_lg.context import LOOP_SUMMARY_MIN_TOKENS

    bound = getattr(ctx, "engineer_loop_summary_cap_tokens", None)
    sizes = compaction_sizes(window, out_limit, system_tokens, compact_at, bound)
    limit, own = summary.get("max_output"), bool(summary.get("own"))
    if summary.get("chosen") and limit:
        reasoning = summary.get("reasoning")
        room = max(LOOP_SUMMARY_MIN_TOKENS, limit - reasoning) if reasoning else limit
        if room < sizes["summary_cap"]:
            if reasoning:
                why = (f"the output limit of its call ({limit}) less the call's reasoning budget ({reasoning}), "
                       f"instead of {sizes['summary_cap']}")
            else:
                why = f"the output limit of its call, instead of {sizes['summary_cap']}"
                if own:
                    why += ("; reasoning that the summary model's entry allows comes out of the same limit and is "
                            "not known here")
            summary["notes"].append(f"the summary is asked for {room} tokens, {why}")
            sizes = compaction_sizes(window, out_limit, system_tokens, compact_at, room)
    if own or getattr(ctx, "engineer_loop_summary_max_output_tokens", None):
        # The summary request holds the part of the conversation that is summarised: about the trigger.
        if own:
            summary["window"] = context_window(ctx, getattr(ctx, "engineer_loop_summary_model", None))
        mine = summary["window"] if own else window
        room = mine - int(limit or 0) - 1000
        if room < sizes["trigger"]:
            whose = ("the summary model's context window" if own else "the loop model's context window")
            summary["notes"].append(
                f"{whose} ({mine} tokens: its registry entry's "
                f"`context_tokens`, else `engineer_loop_context_tokens`) less the summary's output limit leaves "
                f"{room} tokens, under the compaction trigger ({sizes['trigger']}): a conversation at the trigger "
                "may not fit its summary request")
    return sizes


def _tokens_by_model(stats: dict, loop_name: str, summary: dict) -> dict:
    """{model: token split} of every call of the loop: the summary calls a summary model answered under that
    model, everything else (the summaries the loop's client made in its place included, and every call without a
    summary model) under the loop's. The splits add up to `token_split`."""
    total = dict(stats.get("token_split") or dict.fromkeys(TOKEN_SPLIT_KEYS, 0))
    if not summary.get("own"):
        return {loop_name: total}
    part = stats.get("summary_model_token_split") or dict.fromkeys(TOKEN_SPLIT_KEYS, 0)
    out = {loop_name: {k: total[k] - part[k] for k in TOKEN_SPLIT_KEYS}}
    mine = out.setdefault(summary["model"], dict.fromkeys(TOKEN_SPLIT_KEYS, 0))
    for k in TOKEN_SPLIT_KEYS:
        mine[k] += part[k]
    return out


def cache_read_weight(ctx) -> float:
    """`engineer_loop_cache_read_weight` between 0 and 1 (`CACHE_READ_WEIGHT` when unset)."""
    w = getattr(ctx, "engineer_loop_cache_read_weight", None)
    return CACHE_READ_WEIGHT if w is None else min(1.0, max(0.0, float(w)))


def max_model_calls(ctx) -> int:
    """The loop's hard ceiling on model calls, compaction summaries included: `engineer_loop_max_model_calls`, else
    twice the tool-call budget. The token budget discounts cache reads, so it no longer bounds the number of calls."""
    n = getattr(ctx, "engineer_loop_max_model_calls", None)
    return int(n) if n else 2 * int(ctx.engineer_loop_max_tool_calls)


def _pack_of(ctx):
    """The run's data pack (`datapack.pack_of`), or None."""
    from cmbagent_lg.datapack import pack_of

    return pack_of(ctx)


def run_loop(ctx, system_prompt: str, work_dir, step_number: int, attempt: int,
             logs_dir: Optional[Path] = None, user_message: str = "Begin.", step=None,
             inline_bytes: Optional[int] = None) -> dict:
    """Run one loop for step `step_number`, attempt `attempt`, in `work_dir`. Returns the final reply text, why the
    loop stopped, whether the step's script exists, and counts (tool calls, model calls, tokens, wall time,
    background process groups killed). Raises only what the model client raises after its retries."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import ModelRetryMiddleware
    from langchain_core.messages import AIMessage, HumanMessage

    from cmbagent_lg.context import effective_code_execution_timeout
    from cmbagent_lg.llms import transient_model_errors
    from cmbagent_lg.self_debug.prompts import LOOP_ENGINEER_YAML as Y

    t0 = time.time()
    before = file_states(work_dir)
    deadline = t0 + float(ctx.engineer_loop_max_wall_s)
    script_rel = f"codebase/step_{step_number}.py"
    logs = Path(logs_dir) if logs_dir else Path(work_dir) / "logs"
    box = Toolbox(work_dir, logs / f"step_{step_number}_loop_outputs" / f"attempt_{attempt}", script_rel,
                  shell_timeout=min(300, effective_code_execution_timeout(ctx, step)),
                  shell_timeout_max=effective_code_execution_timeout(ctx, step), deadline=deadline,
                  logs_dir=logs, step_number=step_number, attempt=attempt,
                  packages=package_path(ctx, work_dir), install=install_settings(ctx), pack=_pack_of(ctx))
    box.max_calls = int(ctx.engineer_loop_max_tool_calls)
    box.wall_budget = float(ctx.engineer_loop_max_wall_s)
    box.reuse_unchanged = bool(getattr(ctx, "engineer_loop_reuse_unchanged_run", True))
    box.copy_clean_runs = getattr(ctx, "workflow_deadline", None) is not None
    transcript = _Transcript(logs / f"step_{step_number}_loop_attempt_{attempt}.jsonl")
    stats = {"tokens": 0, "output_tokens": 0, "model_calls": 0, "length_cuts": 0, "bad_calls": 0,
             "nudged_missing": False, "nudged_half": False, "stop": None, "final_run_turns": 0, "model_s": 0.0,
             "model_t0": None, "final_run_s": 0.0, "compactions": 0, "compactions_deferred": 0, "compaction_s": 0.0,
             "compaction_tokens": 0, "last_compaction_at": None, "compactions_failed": 0, "dropped": 0,
             "summary_failed_at": None, "stale_usage": set(), "ratio": 1.0, "summary_failures_in_row": 0,
             "shrunk": 0, "budget_tokens": 0, "cache_read_tokens": 0, "summary_calls": 0,
             "summary_retries": 0, "summary_output_cuts": 0, "summary_fallbacks": 0, "summary_model_failures": 0,
             "summary_token_split": dict.fromkeys(TOKEN_SPLIT_KEYS, 0),
             "summary_model_token_split": dict.fromkeys(TOKEN_SPLIT_KEYS, 0),
             "cache_weight": cache_read_weight(ctx)}
    limits = {"tool_calls": int(ctx.engineer_loop_max_tool_calls), "deadline": deadline,
              "tokens": int(ctx.engineer_loop_max_tokens), "start": t0, "cache_weight": stats["cache_weight"],
              "model_calls": max_model_calls(ctx)}
    notes = {k: Y[k] for k in ("budget_reached", "repeated_call", "continue_after_output_limit", "missing_script",
                               "final_run_failed", "final_run_by_loop", "final_run_ok_next", "final_run_fix_next",
                               "half_budget_no_script", "final_run_reserve")}

    max_out = getattr(ctx, "engineer_loop_max_output_tokens", None)
    model = loop_model(ctx, max_out)
    window = context_window(ctx)
    system_tokens = estimate_tokens([HumanMessage(system_prompt)])
    # The output limit the requests carry: the loop's setting, else the model's own.
    out_limit = max_out or getattr(model, "max_tokens", None) or 16000
    compact_at = int(getattr(ctx, "engineer_loop_compact_at_tokens", 90000))
    # The summary call's client (the loop's own unless a setting says otherwise) and the size it is asked for. A
    # summary model that cannot be built ends the run here, before the loop's first call; one that is built and
    # whose requests then fail is replaced, request by request, by the loop's client (`_compaction_middleware`).
    summariser, summary = summary_client(ctx, model)
    sizes = _summary_sizes(ctx, summary, window, out_limit, system_tokens, compact_at)
    for text in summary["notes"]:
        print(f"[engineer_loop] step {step_number} attempt {attempt}: {text}", file=sys.stderr, flush=True)
    trigger, keep = sizes["trigger"], sizes["keep"]
    box.set_inline_cap(inline_bytes or inline_cap_bytes(ctx, system_prompt))
    middleware = [
        _control_middleware(box, transcript, notes, limits, stats),
        _compaction_middleware(summariser, sizes, system_tokens, Y["summary_prompt"], Y["dropped_history"],
                               transcript, stats, box.outputs_dir, box=box, script_note=Y["script_after_compaction"],
                               summary_model=summary["model"], fallback=summary["fallback"],
                               fallback_model=_model_name(ctx, model)),
        ModelRetryMiddleware(max_retries=3, retry_on=transient_model_errors() or (Exception,),
                             on_failure="error", initial_delay=5.0, max_delay=60.0),
    ]
    agent = create_agent(model, make_tools(box, transcript, notes), system_prompt=system_prompt,
                         middleware=middleware)
    transcript.add(kind="start", step=step_number, attempt=attempt, model=_model_name(ctx, model),
                   window=window, compaction_trigger=trigger,
                   compact_at_tokens=compact_at,
                   keep=keep, compaction_hard=sizes["hard"], summary_cap=sizes["summary_cap"],
                   system_tokens=system_tokens, max_output=max_out,
                   reasoning_budget=getattr(ctx, "engineer_loop_reasoning_budget", None),
                   reasoning_control=_reasoning_note(ctx, model, out_limit),
                   habits=getattr(ctx, "engineer_loop_habits", True),
                   # The summary call: its model (the loop's own unless `engineer_loop_summary_model`), the output
                   # limit its requests carry, the bound on its size, and what the loop decided about them.
                   summary_model=summary["model"], summary_max_output=summary["max_output"],
                   summary_cap_tokens=getattr(ctx, "engineer_loop_summary_cap_tokens", None),
                   **({"summary_window": summary["window"]} if "window" in summary else {}),
                   summary_notes=list(summary["notes"]))
    final_text, error = "", None
    try:
        out = agent.invoke({"messages": [HumanMessage(user_message)]},
                           config={"recursion_limit": 6 * limits["tool_calls"] + 50, "tags": ["engineer_loop"]})
        last_ai = next((m for m in reversed(out.get("messages", [])) if isinstance(m, AIMessage)), None)
        final_text = (last_ai.text if last_ai is not None else "") or ""
        if stats["stop"] == "wall-time reserve":
            # The model was stopped to keep the time the final run needs: the loop runs the script itself.
            _reserve_final_run(box, transcript, limits, stats)
        if stats["stop"] and stats["stop"].endswith("budget"):
            # As opencode's last allowed step: one more call, without tools, for what was done and what remains,
            # which the next attempt is given.
            t_wrap = time.time()
            final_text = _wrap_up(model, system_prompt, out.get("messages", []), Y["wrap_up"], stats, transcript)
            stats["model_s"] += time.time() - t_wrap
    except Exception as e:  # noqa: BLE001 - reported to the caller with what the loop left on disk
        error = e
    finally:
        killed = box.kill_background()
    stats["stop"] = stats["stop"] or ("error" if error else "done")
    after = file_states(work_dir)
    written = sorted(k for k, v in after.items() if before.get(k) != v)
    from cmbagent_lg.self_debug import final_run as _fr

    try:
        fr_state, fr_rec, fr_why = box.final_run_state()
    except Exception as e:  # noqa: BLE001 - the record is a saving, not a condition of the step
        fr_state, fr_rec, fr_why = "none", None, f"not checked ({type(e).__name__})"
    res = {"final_text": redact(final_text.strip()), "stop": stats["stop"], "script_exists": box.script.exists(),
           "script_path": script_rel, "script_ran_ok": box.script_ran_since_change(), "tool_calls": box.calls,
           "model_calls": stats["model_calls"], "tokens": stats["tokens"], "output_tokens": stats["output_tokens"],
           "budget_tokens": stats["budget_tokens"], "cache_read_tokens": stats["cache_read_tokens"],
           # Every call's tokens split (`usage_split`), summed over the loop's calls, compaction summaries and the
           # closing account included; and the compaction setting and trigger the loop ran with.
           "token_split": dict(stats.get("token_split") or dict.fromkeys(TOKEN_SPLIT_KEYS, 0)),
           "compaction_trigger": sizes["trigger"], "compact_at_tokens": compact_at,
           "context_window": window, "system_tokens": system_tokens,
           "summary_calls": stats["summary_calls"], "reread_notes": box.reread_notes,
           # The summary calls: their model, how many made the empty-answer retry (both requests' tokens are in
           # every count), how many replies with text ended at the output limit, how many the loop's client made
           # because the summary model's request failed, their tokens split, and every token of the loop by the
           # model that was asked, for a cost per model when the summary has its own.
           "summary_model": summary["model"], "summary_retries": stats["summary_retries"],
           "summary_output_cuts": stats["summary_output_cuts"], "summary_fallbacks": stats["summary_fallbacks"],
           "summary_token_split": dict(stats["summary_token_split"]),
           "summary_cap": sizes["summary_cap"], "summary_max_output": summary["max_output"],
           "tokens_by_model": _tokens_by_model(stats, _model_name(ctx, model), summary),
           # Only when a run of the step's script was not made again (`Toolbox.unchanged_final_run`).
           **({"reused_final_runs": list(box.reused_final_runs)} if box.reused_final_runs else {}),
           # The model that answered the loop's calls (the loop has no fallback: the configured engineer model).
           "model": _model_name(ctx, model),
           # Every run of the step's script, for the engine's reading of a step that ran out of budget
           # (`deep_research/exhaustion.py`): exit code, timeout, wall time, the timeout it ran under, a traceback.
           "script_runs": [{k: r.get(k) for k in ("rc", "timed_out", "wall_s", "timeout_s", "traceback", "by")}
                           for r in box.script_runs],
           "wall_s": round(time.time() - t0, 1), "background_killed": killed, "written": written,
           "compactions": stats["compactions"],
           "compactions_deferred": stats["compactions_deferred"], "compaction_s": round(stats["compaction_s"], 1),
           "compaction_tokens": stats["compaction_tokens"], "compactions_failed": stats["compactions_failed"],
           "history_dropped": stats["dropped"], "token_ratio": round(stats["ratio"], 2),
           "model_s": round(stats["model_s"], 1), "tool_s": round(box.tool_s, 1),
           "final_run_s": round(stats["final_run_s"], 1), "final_runs": len(box.final_runs),
           "final_run_state": fr_state, "final_run_why": fr_why, "final_run": _fr.summary(fr_rec),
           "final_run_ok": fr_state == "ok",
           "error": f"{type(error).__name__}: {str(error)[:300]}" if error else None}
    if box.pack is not None:
        # Only with a data pack: a run without one keeps the end record of before.
        try:
            res["data_pack"] = box.pack_usage(written)
        except Exception as e:  # noqa: BLE001 - the record is a saving, not a condition of the step
            res["data_pack"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    transcript.add(kind="end", **{k: v for k, v in res.items() if k != "final_text"})
    print(f"[engineer_loop] step {step_number} attempt {attempt}: stop={res['stop']} tool_calls={res['tool_calls']} "
          f"model_calls={res['model_calls']} tokens={res['tokens']} (budget {res['budget_tokens']}) wall={res['wall_s']}s "
          f"model={res['model_s']}s tools={res['tool_s']}s compactions={res['compactions']} "
          f"({res['compaction_s']}s) final_run={fr_state} "
          f"script={'yes' if res['script_exists'] else 'no'} background_killed={killed}"
          + (f" error={res['error']}" if error else ""), file=sys.stderr, flush=True)
    if error is not None and not res["script_exists"]:
        raise error
    return res


def engineer_result(res: dict, script_text: Optional[str]) -> tuple:
    """(explanation, script) of a loop for `format_engineer`: the final reply and the script on disk, or a script
    that fails with the reason when there is none. No markdown round trip, so a code block in the final reply cannot
    end up in the script."""
    explanation = res.get("final_text") or "(the loop ended without a final message)"
    explanation += (f"\n\n[loop: stopped by {res.get('stop')}; {res.get('tool_calls')} tool calls, "
                    f"{res.get('model_calls')} model calls, {res.get('wall_s')} s]")
    if script_text is None or not script_text.strip():
        reason = (f"the loop engineer ended ({res.get('stop')}) without writing {res.get('script_path')}, so this "
                  "attempt has no script")
        script_text = 'if __name__ == "__main__":\n    print(%r)\n    raise SystemExit(%r)\n' % (reason, reason)
    return explanation, script_text
