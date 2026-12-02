"""The loop engineer (`PlanContext.engineer_mode = "loop"`): one attempt of a step is a tool-calling loop.

The one-shot engineer writes a whole script per attempt, and every error costs an execution, an evaluator call and
one of the step's attempts. Here the model works in the run directory with six tools (`shell`, `read`, `write`,
`edit`, `grep`, `glob`): it probes the installed packages, runs code, sees the error at once, edits the line at
fault and runs again, and leaves the step's script at `codebase/step_N.py`. The engineer node then hands that script
to `format_engineer` as if the one-shot engineer had written it, so the executor runs it again and everything after
(static and API pre-flights, `output_postcondition`, both evaluators, the replanner) is unchanged.

Adapted from opencode (MIT License, Copyright (c) 2025 opencode; github.com/sst/opencode at 5bd404bb; see NOTICE
and docs/opencode_engineer_spec.md): the session loop (a reply without a tool call ends it), the semantics of the
read / edit / write tools (line-numbered pages; an exact edit that must match once), output truncation with the full
text kept in a file, the continuation note after a reply cut at the output limit, and the compaction summary
template. Differences, each for a reason found in the benchmark traces: a command still running at its timeout is
killed rather than moved to the background, and processes left in the background are killed when the loop ends (an
opencode run waited 34 minutes for one); three identical tool calls in a row are refused; the loop reminds the model
once when it stops without the step's script, or without having run it since its last change.

Built on LangChain's `create_agent` with its `SummarizationMiddleware` (compaction) and `ModelRetryMiddleware`; the
budgets (tool calls, wall time, tokens), the output-limit continuation and the stop checks are one middleware here.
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
from functools import partial
from pathlib import Path
from typing import Any, Callable, Optional

MAX_LINES = 2000                 # tool output kept inline, as in opencode
MAX_BYTES = 50 * 1024
_HEAD_SHARE = 0.4                # of a cut output: the first 40 % and the last 60 % (errors come last)
_GREP_MAX_MATCHES = 200
_GREP_MAX_FILE_BYTES = 4 * 1024 * 1024
_GLOB_MAX = 300
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".mypy_cache", ".pytest_cache"}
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
                 deadline: Optional[float] = None, python: Optional[str] = None):
        self.root = Path(root).resolve()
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
        sec = _Secrets.get()
        env = {k: v for k, v in os.environ.items()
               if not _SECRET_ENV.search(k) and k not in _DROP_ENV and v not in sec.values
               and not (v.startswith("/") and sec.denied(Path(v), self.root))}
        bindir = str(Path(self.python).parent)
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        # A scratch home: `~`, however it is spelled in a command, reaches no credential; the user's own
        # site-packages stay importable.
        import site

        env.setdefault("PYTHONUSERBASE", site.getuserbase())
        home = self.outputs_dir.parent / "home"
        home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(home)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("MPLBACKEND", "Agg")
        return env

    # shell
    def shell(self, command: str, timeout_s: Optional[int] = None) -> str:
        if not command or not command.strip():
            return "Error: empty command."
        bad = _Secrets.get().named_in(command, self.root)
        if bad:
            return f"Error: the command names {bad}, which holds credentials; it was not run."
        t = self.shell_timeout if not timeout_s else max(1, min(int(timeout_s), self.shell_timeout_max))
        if self.deadline is not None:
            t = max(1, min(t, int(self.deadline - time.time()) + 1))
        with self._lock:
            self.n_shell += 1
            out_path = self.outputs_dir / f"shell_{self.n_shell:03d}.txt"
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        runs_script = self.script_rel in command or str(self.script) in command
        mtime = self.script.stat().st_mtime if runs_script and self.script.exists() else None
        t0 = time.time()
        timed_out = False
        with open(out_path, "wb") as fh:
            argv = ["/bin/bash", "-c", command]
            profile = _sandbox_profile([str(x) for x in _Secrets.get().paths])
            if profile:
                argv = ["/usr/bin/sandbox-exec", "-p", profile] + argv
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
        shown, cut = truncate(text, None)
        if cut:
            shown, _ = truncate(text, out_path)
        else:
            out_path.unlink(missing_ok=True)
        background = _group_alive(proc.pid)
        if not background:
            self.groups.discard(proc.pid)
        if runs_script:
            self.script_runs.append({"mtime": mtime, "rc": rc, "timed_out": timed_out})
        notes = []
        if timed_out:
            notes.append(f"Timed out after {t} s: the command and every process it started were killed.")
        elif rc != 0:
            notes.append(f"Exit code: {rc}")
        if background and not timed_out:
            notes.append(f"Processes this command left running in the background (process group {proc.pid}) are "
                         "killed when the step ends.")
        if elapsed > 30:
            notes.append(f"Wall time: {elapsed:.0f} s")
        body = shown.rstrip("\n") if shown.strip() else "(no output)"
        return body + ("\n\n" + "\n".join(notes) if notes else "")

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
            page = entries[offset - 1: offset - 1 + limit]
            out = [f"Directory {self._show(p)}, entries {offset}-{offset + len(page) - 1} of {len(entries)}"] + page
            if offset - 1 + limit < len(entries):
                out.append(f"[more entries: continue with offset {offset + limit}]")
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
        out, size, last = [], 0, offset - 1
        for i in range(offset - 1, min(len(lines), offset - 1 + limit)):
            line = lines[i] if len(lines[i]) <= 2000 else lines[i][:2000] + " [line cut at 2000 characters]"
            size += len(line) + 8
            if size > MAX_BYTES and out:
                break
            out.append(f"{i + 1}: {line}")
            last = i + 1
        head = f"File {self._show(p)}, lines {offset}-{last} of {len(lines)}"
        tail = [f"[more lines: continue with offset {last + 1}]"] if last < len(lines) else []
        return "\n".join([head] + out + tail)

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

    # state read by the loop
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
    """The six tools as LangChain tools. Each call is counted, logged, refused when it repeats the two calls before
    it or when the tool-call budget is spent."""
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
                try:
                    out = redact(fn(**kwargs))
                except Exception as e:  # noqa: BLE001 - a tool never ends the loop
                    out = redact(f"Error: {type(e).__name__}: {e}")
                with box._lock:
                    box.recent = (box.recent + [(key, hash(out))])[-_REPEAT_LIMIT:]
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
        list a directory. `offset` is the first line, `limit` the number of lines (at most 2000 or 50 KB per call)."""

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

    tools = []
    for name, sig in (("shell", shell), ("read", read), ("write", write), ("edit", edit), ("grep", grep),
                      ("glob", glob)):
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
    """The engineer's chat model (the `coder` role) with the loop's output limit and reasoning budget."""
    from cmbagent_lg.llms import chat_model

    base = chat_model(ctx.engineer_model, "coder")
    update: dict = {}
    if max_output and hasattr(base, "max_tokens"):
        update["max_tokens"] = int(max_output)
    budget = getattr(ctx, "engineer_loop_reasoning_budget", None)
    if budget is not None and hasattr(base, "extra_body"):
        body = dict(getattr(base, "extra_body", None) or {})
        if int(budget) <= 0:
            body.pop("reasoning_budget_tokens", None)
            body.pop("reasoning_budget_message", None)
        else:
            body["reasoning_budget_tokens"] = int(budget)
        update["extra_body"] = body or None
    return base.model_copy(update=update) if update else base


def context_window(ctx, model: Optional[str] = None) -> int:
    """The context window of `model` (default: the engineer's): its registry entry's `context_tokens`, else
    `engineer_loop_context_tokens`."""
    from cmbagent_lg.llms import endpoints

    try:
        e = endpoints().get(model or ctx.engineer_model or "") or {}
    except Exception:  # noqa: BLE001 - a registry problem surfaces at the model call, not here
        e = {}
    return int(e.get("context_tokens") or getattr(ctx, "engineer_loop_context_tokens", 65536))


def estimate_tokens(messages) -> int:
    """A conservative token count of messages (3 characters a token: code and numbers are denser than prose)."""
    from langchain_core.messages.utils import count_tokens_approximately

    return count_tokens_approximately(messages, chars_per_token=3.0)


def _control_middleware(box: Toolbox, transcript: _Transcript, notes: dict, limits: dict, stats: dict):
    """Budgets, the output-limit continuation, unparsable tool calls and the stop checks, as one middleware."""
    from langchain.agents.middleware import AgentMiddleware, hook_config
    from langchain_core.messages import AIMessage, HumanMessage

    class LoopControl(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime) -> dict[str, Any] | None:
            first = state["messages"][0] if state["messages"] else None
            if (isinstance(first, HumanMessage) and (first.additional_kwargs or {}).get("lc_source") == "summarization"
                    and first.id not in stats["summaries"]):
                stats["summaries"].append(first.id)
                transcript.add(kind="compaction", messages_after=len(state["messages"]), summary=first.text[:6000])
            why = None
            if box.calls >= limits["tool_calls"]:
                why = "tool-call"
            elif time.time() >= limits["deadline"]:
                why = "wall-time"
            elif stats["tokens"] >= limits["tokens"]:
                why = "token"
            elif box.refusals >= _MAX_REPEAT_REFUSALS:
                why = "repeated-call"
            if why:
                stats["stop"] = f"{why} budget"
                transcript.add(kind="stop", reason=stats["stop"])
                return {"jump_to": "end"}
            return None

        @hook_config(can_jump_to=["model", "end"])
        def after_model(self, state, runtime) -> dict[str, Any] | None:
            msg = state["messages"][-1]
            if not isinstance(msg, AIMessage):
                return None
            stats["model_calls"] += 1
            usage = msg.usage_metadata or {}
            stats["tokens"] += int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
            stats["output_tokens"] += int(usage.get("output_tokens") or 0)
            meta = msg.response_metadata or {}
            finish = meta.get("finish_reason") or meta.get("stop_reason")
            if str(finish).lower() in ("length", "max_tokens"):
                finish = "length"         # the output limit, as OpenAI-compatible, Anthropic and Gemini name it
            transcript.add(kind="model", text=msg.text[:8000], tool_calls=[
                {"name": c["name"], "args": c["args"]} for c in msg.tool_calls], finish=finish, usage=usage,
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
            if box.script.exists() and not box.script_ran_since_change() and not stats["nudged_run"]:
                stats["nudged_run"] = True
                return {"messages": [HumanMessage(notes["not_run_since_change"].format(
                    script_path=box.script_rel).strip())], "jump_to": "model"}
            stats["stop"] = stats["stop"] or "done"
            return None

    return LoopControl()


_ENGINE_DIRS = {"codebase", "logs", "planning", "reports", "chats", ".git", "__pycache__"}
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
    usage = getattr(reply, "usage_metadata", None) or {}
    stats["tokens"] += int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    text = (reply.text or "").strip()
    transcript.add(kind="wrap_up", text=text[:8000])
    return text


def run_loop(ctx, system_prompt: str, work_dir, step_number: int, attempt: int,
             logs_dir: Optional[Path] = None, user_message: str = "Begin.", step=None) -> dict:
    """Run one loop for step `step_number`, attempt `attempt`, in `work_dir`. Returns the final reply text, why the
    loop stopped, whether the step's script exists, and counts (tool calls, model calls, tokens, wall time,
    background process groups killed). Raises only what the model client raises after its retries."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import ModelRetryMiddleware, SummarizationMiddleware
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
                  shell_timeout_max=effective_code_execution_timeout(ctx, step), deadline=deadline)
    box.max_calls = int(ctx.engineer_loop_max_tool_calls)
    transcript = _Transcript(logs / f"step_{step_number}_loop_attempt_{attempt}.jsonl")
    stats = {"tokens": 0, "output_tokens": 0, "model_calls": 0, "length_cuts": 0, "bad_calls": 0,
             "nudged_missing": False, "nudged_run": False, "stop": None, "summaries": []}
    limits = {"tool_calls": int(ctx.engineer_loop_max_tool_calls), "deadline": deadline,
              "tokens": int(ctx.engineer_loop_max_tokens)}
    notes = {k: Y[k] for k in ("budget_reached", "repeated_call", "continue_after_output_limit", "missing_script",
                               "not_run_since_change")}

    max_out = getattr(ctx, "engineer_loop_max_output_tokens", None)
    model = loop_model(ctx, max_out)
    window = context_window(ctx)
    system_tokens = estimate_tokens([HumanMessage(system_prompt)])
    room = window - int(max_out or 16000) - system_tokens - 3000
    # Never above the room the window leaves (a small window with a long prompt compacts early rather than overflow).
    trigger = max(min(4000, room), min(room, int(getattr(ctx, "engineer_loop_compact_at_tokens", 90000)) - system_tokens))
    keep = max(3000, min(12000, trigger // 3))
    middleware = [
        _control_middleware(box, transcript, notes, limits, stats),
        SummarizationMiddleware(model, trigger=("tokens", trigger), keep=("tokens", keep),
                                token_counter=estimate_tokens, summary_prompt=Y["summary_prompt"],
                                trim_tokens_to_summarize=None),
        ModelRetryMiddleware(max_retries=3, retry_on=transient_model_errors() or (Exception,),
                             on_failure="error", initial_delay=5.0, max_delay=60.0),
    ]
    agent = create_agent(model, make_tools(box, transcript, notes), system_prompt=system_prompt,
                         middleware=middleware)
    transcript.add(kind="start", step=step_number, attempt=attempt, window=window, compaction_trigger=trigger,
                   keep=keep, system_tokens=system_tokens, max_output=max_out,
                   reasoning_budget=getattr(ctx, "engineer_loop_reasoning_budget", None),
                   habits=getattr(ctx, "engineer_loop_habits", True))
    final_text, error = "", None
    try:
        out = agent.invoke({"messages": [HumanMessage(user_message)]},
                           config={"recursion_limit": 6 * limits["tool_calls"] + 50, "tags": ["engineer_loop"]})
        last_ai = next((m for m in reversed(out.get("messages", [])) if isinstance(m, AIMessage)), None)
        final_text = (last_ai.text if last_ai is not None else "") or ""
        if stats["stop"] and stats["stop"].endswith("budget"):
            # As opencode's last allowed step: one more call, without tools, for what was done and what remains,
            # which the next attempt is given.
            final_text = _wrap_up(model, system_prompt, out.get("messages", []), Y["wrap_up"], stats, transcript)
    except Exception as e:  # noqa: BLE001 - reported to the caller with what the loop left on disk
        error = e
    finally:
        killed = box.kill_background()
    stats["stop"] = stats["stop"] or ("error" if error else "done")
    after = file_states(work_dir)
    written = sorted(k for k, v in after.items() if before.get(k) != v)
    res = {"final_text": redact(final_text.strip()), "stop": stats["stop"], "script_exists": box.script.exists(),
           "script_path": script_rel, "script_ran_ok": box.script_ran_since_change(), "tool_calls": box.calls,
           "model_calls": stats["model_calls"], "tokens": stats["tokens"], "output_tokens": stats["output_tokens"],
           "wall_s": round(time.time() - t0, 1), "background_killed": killed, "written": written, "compactions": len(stats["summaries"]),
           "error": f"{type(error).__name__}: {str(error)[:300]}" if error else None}
    transcript.add(kind="end", **{k: v for k, v in res.items() if k != "final_text"})
    print(f"[engineer_loop] step {step_number} attempt {attempt}: stop={res['stop']} tool_calls={res['tool_calls']} "
          f"model_calls={res['model_calls']} tokens={res['tokens']} wall={res['wall_s']}s "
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
