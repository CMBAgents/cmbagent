"""The loop engineer's final run of a step's script, and the executor's use of it.

A loop step is not done until the step's script has been run as the engine runs it -- `python codebase/step_N.py`
from the run directory, with no arguments -- to the end with exit code 0. The loop records that run in
`logs/step_N_final_run.json` (`execute`):
- the hash of the script, and of every other file under `codebase/` (cross-step imports, subpackages, configuration),
  scratch directories, bytecode and run logs excepted;
- the interpreter, a digest of the environment the script ran with, the exit code, whether it timed out, the wall
  time, the timeout;
- stdout and stderr, kept whole in files beside the record, with their hashes;
- the run directory as the executor's manifest walk sees it, before and after the run, the files the run wrote with
  a hash of each (files over `_HASH_MAX_BYTES` by size and time only), and a digest of every file of the run
  directory (`tree_signature`), which also covers what the manifest walk skips: hidden files, tracker and cache
  directories, directories with more entries than the walk lists.
Files the script reads are not recorded: telling them apart needs an audit hook in the interpreter, which would
make the recorded run differ from the engine's.

The executor uses the record instead of running the script again (`reusable`) only when all of these hold; when in
doubt, it runs the script:
- `PlanContext.loop_trust_final_run` is on (the default);
- the record and its stream files are the ones the loop wrote: their digests, carried in graph state by the engine
  (never read from disk alone), match;
- the run exited 0 without a timeout, with the engine's interpreter and the environment the executor would give the
  script (`env_digest`), and the script did not change while it ran;
- the script the executor is given has the recorded hash, no file under `codebase/` was added, removed or changed,
  and no file of `codebase/` names the scratch directory;
- the run directory is exactly as the run left it: the manifest walk sees the same files, every directory was
  listed whole (no cap hit, no directory over the per-directory limit, no symlinked directory besides a top-level
  `data`), and the digest of every file is complete and unchanged.
It then builds the manifest from the two recorded walks (`manifest_walks`), so `output_postcondition`, the
evaluators, the step history and later steps read what a rerun would give them.

The loop's stop rule (`still_current(..., strict=False)`) asks less: it accepts the loop's own successful run when no
difference can be shown, even where the run directory is too large to compare whole, so such a step is not re-run
again and again inside the loop; only the executor's reuse is refused then.

Not covered: files outside the run directory the script reads, which could change between the loop's end and the
executor.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from cmbagent_lg.self_debug import attempt_manifest as _am

RECORD_VERSION = 2
_HASH_MAX_BYTES = 256 * 1024 * 1024        # a written file larger than this is recorded by size and time only
_HASH_TOTAL_MAX = 2 * 1024 * 1024 * 1024   # bytes hashed per run at most
STREAM_CAP = 20 * 1024 * 1024              # bytes of stdout or stderr read back (head and tail halves)
_SIG_MAX_FILES = 50_000                    # entries `tree_signature` reads before it gives up
_SIG_MAX_S = 30.0
_CODEBASE_MAX_FILES = 2000
_PYTHON_NAME = re.compile(r"^python(?:3(?:\.\d+)?)?$")
_SCRATCH = re.compile(r"^step_\d+_scratch$")
_NOISE_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini", ".directory"})
_NOISE_DIRS = frozenset({".git", ".ipynb_checkpoints", ".Trashes", ".Spotlight-V100", ".fseventsd"})


def record_path(logs_dir, step_number) -> Path:
    return Path(logs_dir) / f"step_{step_number}_final_run.json"


def sha256_text(text: str) -> str:
    """The hash of a script's text as Python reads it (line endings normalised, as `read_text` gives them)."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8", "surrogateescape")).hexdigest()


def is_regular(p) -> bool:
    """A regular file (after symlinks): never a pipe, socket or device, which would block or never end a read."""
    try:
        return stat.S_ISREG(os.stat(p).st_mode)
    except (OSError, ValueError):
        return False


def script_sha256(p) -> Optional[str]:
    if not is_regular(p):
        return None
    try:
        return sha256_text(Path(p).read_text(errors="surrogateescape"))
    except OSError:
        return None


def sha256_file(p, limit: Optional[int] = None) -> Optional[str]:
    """The file's sha256, or None when it is unreadable, not a regular file, or larger than `limit` bytes."""
    if not is_regular(p):
        return None
    try:
        p = Path(p)
        if limit is not None and p.stat().st_size > limit:
            return None
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def env_digest(env: dict) -> str:
    """A digest of an environment (names and values), to tell whether two runs had the same one."""
    return hashlib.sha256(json.dumps(sorted(env.items())).encode("utf-8", "surrogateescape")).hexdigest()


SPECIAL = "special:"   # prefix of an entry that cannot be compared by content (a pipe, a socket, a linked directory)


def codebase_hashes(codebase: Path, script: Path) -> dict:
    """{relative path: sha256} of every file under `codebase/` except the step's own script, the scratch
    directories (`step_N_scratch/`), bytecode and the run logs (`step_*.log`). A symlink to a file is hashed by its
    target's content, with the target named. An entry whose content cannot be compared (a symlinked directory, a
    pipe, a socket, a device: never opened, a read could block) is recorded as `special:<what>`, which makes the
    executor's reuse impossible. {"<incomplete>": why} when there are more than `_CODEBASE_MAX_FILES` files."""
    out: dict = {}
    codebase, script = Path(codebase), Path(script).resolve()
    if not codebase.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(codebase):
        rel_dir = Path(dirpath).relative_to(codebase)
        keep = []
        for d in sorted(dirnames):
            if d == "__pycache__" or (not rel_dir.parts and _SCRATCH.match(d)):
                continue
            if (Path(dirpath) / d).is_symlink():
                out[str(rel_dir / d)] = SPECIAL + "symlinked directory -> " + os.readlink(Path(dirpath) / d)
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            p = Path(dirpath) / f
            if f.endswith(".pyc") or (not rel_dir.parts and f.startswith("step_") and f.endswith(".log")):
                continue
            try:
                if p.resolve() == script:
                    continue
            except OSError:
                pass
            if not is_regular(p):
                out[str(rel_dir / f)] = SPECIAL + ("broken link" if p.is_symlink() else "not a regular file")
            elif p.is_symlink():
                out[str(rel_dir / f)] = f"link to {os.path.realpath(p)}: {sha256_file(p)}"
            else:
                out[str(rel_dir / f)] = sha256_file(p)
            if len(out) > _CODEBASE_MAX_FILES:
                return {"<incomplete>": f"more than {_CODEBASE_MAX_FILES} files under codebase/"}
    return out


def names_scratch(codebase: Path, script: Path) -> Optional[str]:
    """The first file under `codebase/` (the script included, scratch directories excluded) that names a scratch
    directory, whose files are not compared; None when none does."""
    files = [Path(script)] + [Path(codebase) / k for k in codebase_hashes(codebase, script) if not k.startswith("<")]
    for p in files:
        if p.suffix not in (".py", ".json", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".txt") or not is_regular(p):
            continue
        try:
            if re.search(r"step_\d+_scratch", p.read_text(errors="replace")):
                return str(p.name)
        except OSError:
            continue
    return None


def tree_signature(root) -> dict:
    """A digest of every file in the run directory, the engine's own top-level directories and bytecode excepted,
    including what the manifest walk does not list file by file: hidden files and directories, tracker and cache
    directories, and directories over the walk's per-directory limit. Left out as well: what a desktop or a version
    tool writes on its own and no script reads (`_NOISE_FILES`, `._*` resource forks, `_NOISE_DIRS`), so a file
    browser opening the directory does not make a finished run look changed. {"digest", "files", "complete",
    "why"}; not complete when a symlinked directory (other than a top-level `data`) or a special file (a pipe, a
    socket, a device) is present, or the walk passed `_SIG_MAX_FILES` entries or `_SIG_MAX_S` seconds."""
    root = Path(root)
    h = hashlib.sha256()
    n, t0, why = 0, time.time(), None
    stack = [(root, "")]
    while stack:
        d, rel_d = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            rel = f"{rel_d}/{e.name}" if rel_d else e.name
            n += 1
            if n > _SIG_MAX_FILES or time.time() - t0 > _SIG_MAX_S:
                return {"digest": None, "files": n, "complete": False,
                        "why": f"more than {_SIG_MAX_FILES} entries or {_SIG_MAX_S:.0f} s"}
            try:
                if e.is_symlink():
                    target = os.readlink(e.path)
                    if e.is_dir() and not (rel_d == "" and e.name == "data"):
                        why = why or f"the symlinked directory {rel}"
                    elif e.is_dir():
                        stack.append((Path(e.path), rel))
                        continue
                    h.update(f"L {rel} {target}\n".encode("utf-8", "surrogateescape"))
                    continue
                if e.is_dir(follow_symlinks=False):
                    if (rel_d == "" and e.name in _am.ENGINE_DIRS) or e.name == "__pycache__" \
                            or e.name in _NOISE_DIRS:
                        continue
                    stack.append((Path(e.path), rel))
                    continue
                if e.name.endswith(".pyc") or (rel_d == "" and e.name in _am.ENGINE_FILES) \
                        or e.name in _NOISE_FILES or e.name.startswith("._"):
                    continue
                s = e.stat(follow_symlinks=False)
                if not stat.S_ISREG(s.st_mode):
                    why = why or f"the special file {rel}"
                    continue
                h.update(f"F {rel} {s.st_size} {s.st_mtime_ns} {s.st_ctime_ns} {s.st_ino}\n"
                         .encode("utf-8", "surrogateescape"))
            except OSError:
                continue
    return {"digest": h.hexdigest(), "files": n, "complete": why is None, "why": why}


def is_final_run_command(command: str, root: Path, script: Path, python: str) -> bool:
    """True when `command` is exactly the engine's run of the step's script: a Python interpreter (`python`,
    `python3`, `python3.X`, or the engine's own by path) followed by the script's path and nothing else."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if len(parts) != 2:
        return False
    py, target = parts
    if "/" in py:
        try:
            if Path(py).resolve() != Path(python).resolve() and Path(py).parent != Path(python).parent:
                return False
        except OSError:
            return False
        if not _PYTHON_NAME.match(Path(py).name):
            return False
    elif not _PYTHON_NAME.match(py):
        return False
    p = Path(os.path.expanduser(target))
    p = p if p.is_absolute() else Path(root) / p
    try:
        return p.resolve() == Path(script).resolve()
    except OSError:
        return False


# The prefix that asks for a run of the step's script even when an unchanged earlier run could stand for it
# (`loop_engineer.Toolbox.shell`): for a script that reads state outside the run directory.
FORCE_PREFIX = "FORCE_RUN=1"
# What may surround the engine's command in a run that is the same run (`final_run_form`).
_VIEWER = re.compile(r"^(tail|head|grep|egrep|sed\s+-n|cut|wc|cat|ls|echo|printf|du|stat|nl|sort|uniq|column)\b")
# A display pipeline may also copy what it shows to files with `tee` (`tee_targets`).
_PIPE_FILTER = re.compile(r"^(tee|tail|head|grep|egrep|sed\s+-n|cut|wc|cat|nl|sort|uniq|column)\b")


def _segments(text: str) -> Optional[list]:
    """`text` split at top-level `;`, `&&` and `||` (outside quotes), or None when it cannot be split safely."""
    out, cur, quote, i = [], "", None, 0
    while i < len(text):
        c = text[i]
        if quote:
            cur += c
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
            cur += c
        elif c == ";" or text.startswith("&&", i) or text.startswith("||", i):
            out.append(cur.strip())
            cur = ""
            i += 1 if c == ";" else 2
            continue
        else:
            cur += c
        i += 1
    if quote:
        return None
    out.append(cur.strip())
    return [x for x in out if x]


def _segments_with_ops(text: str) -> Optional[list]:
    """[(segment, operator before it)] for `text` split at top-level `;`, `&&` and `||` (outside quotes); the first
    operator is "". None when it cannot be split safely."""
    out, cur, quote, i, op = [], "", None, 0, ""
    while i < len(text):
        c = text[i]
        if quote:
            cur += c
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
            cur += c
        elif c == ";" or text.startswith("&&", i) or text.startswith("||", i):
            out.append((cur.strip(), op))
            op = ";" if c == ";" else text[i:i + 2]
            cur = ""
            i += 1 if c == ";" else 2
            continue
        else:
            cur += c
        i += 1
    if quote:
        return None
    out.append((cur.strip(), op))
    return [(s, o) for s, o in out if s]


# Commands before a run of the step's script that would change how that run behaves, not just the files it reads:
# its environment, its working directory, its shell, a background job.
_PREFIX_REFUSED = re.compile(r"^(export|unset|source|\.|exec|exit|set|alias|ulimit|umask|pushd|popd)\b|^[A-Za-z_]\w*=\S*$"
                             r"|&\s*$")


def prefixed_final_run(command: str, root: Path, script: Path, python: str) -> Optional[dict]:
    """A command that makes something and then runs the step's script as the engine runs it, `<commands> && <run>`
    (or `;`): {"prefix": the commands before, "gate": "&&" or ";", "rest": the run and what follows it, "form":
    `final_run_form` of the rest}. The commands before are run first, as any command; then the run is made and
    recorded as the final run, with the script's state after them. None when the command is not of that form, when
    the run part is not one (`final_run_form`), or when a command before it would change the run itself rather than
    the files it reads (`_PREFIX_REFUSED`: the environment, a shell setting, a background job, a `cd` away from the
    run directory). A benchmark loop ran its first full run as `sed -i '...' codebase/step_1.py && time python
    codebase/step_1.py 2>&1 | tail -60`; it was not recorded as the final run, and the same 309 GB were read again."""
    text = (command or "").strip()
    if not text or "\n" in text or "`" in text or "$(" in text:
        return None
    segs = _segments_with_ops(text)
    if not segs or len(segs) < 2:
        return None
    for i in range(1, len(segs)):
        seg, op = segs[i]
        if op not in ("&&", ";"):
            continue
        rest = seg + "".join(f" {o} {s}" for s, o in segs[i + 1:])
        form = final_run_form(rest, root, script, python)
        if form is None:
            continue
        prefix_parts = segs[:i]
        for s, o in prefix_parts:
            if o == "||" or _PREFIX_REFUSED.search(s):
                return None
            if s.startswith("cd "):
                try:
                    cd = shlex.split(s)
                    if len(cd) != 2 or (Path(root) / os.path.expanduser(cd[1])).resolve() != Path(root).resolve():
                        return None
                except (ValueError, OSError):
                    return None
        prefix = prefix_parts[0][0] + "".join(f" {o} {s}" for s, o in prefix_parts[1:])
        return {"prefix": prefix, "gate": op, "rest": rest, "form": form}
    return None


def final_run_form(command: str, root: Path, script: Path, python: str) -> Optional[dict]:
    """How `command` runs the step's script as the engine runs it, wrapped only in what changes where its output is
    shown or how long it may run; None when it does anything else. Accepted around the engine's command
    (`is_final_run_command`): a `cd` to the run directory first; `time` and `timeout N` before it; stream
    redirections after it (`2>&1`, `> file`, ...); one pipeline of display filters after it (`| tail -60`,
    `| grep -v x | head`); and, after it, commands that only show things (`echo "EXIT=$?"`, `tail log`, `ls data`).
    {"timeout_s": N or None, "redirect": [(stream, path, append)], "filter": text or None, "after": text or None}.
    In a benchmark, loops ran their full runs as `cd <run dir> && time python codebase/step_N.py 2>&1 | tail -60` or
    with `> run.log 2>&1; echo "EXIT=$?"`, five times in one step, none recorded as the final run, and the executor
    ran the script once more after the loop ended on its wall budget."""
    text = (command or "").strip()
    if not text or "\n" in text or "`" in text or "$(" in text or "<" in text:
        return None
    segs = _segments(text)
    if not segs:
        return None
    if segs[0].startswith("cd "):
        try:
            cd = shlex.split(segs[0])
            same = len(cd) == 2 and (Path(root) / os.path.expanduser(cd[1])).resolve() == Path(root).resolve()
        except (ValueError, OSError):
            return None
        if not same:
            return None
        segs = segs[1:]
    if not segs:
        return None
    run, after = segs[0], segs[1:]
    if any(not _VIEWER.match(a) or "|" in a.replace("||", "") and not all(
            _VIEWER.match(x.strip()) for x in a.split("|")) for a in after):
        return None
    pipes = [x.strip() for x in run.split("|")]
    if any(not _PIPE_FILTER.match(x) for x in pipes[1:]):
        return None
    try:
        parts = shlex.split(pipes[0])
    except ValueError:
        return None
    timeout_s = None
    force = bool(parts) and parts[0] == FORCE_PREFIX
    if force:
        parts = parts[1:]
    if parts and parts[0] == "time":
        parts = parts[1:]
    if len(parts) >= 2 and parts[0] == "timeout" and re.match(r"^\d+(\.\d+)?s?$", parts[1]):
        timeout_s = int(float(parts[1].rstrip("s")))
        parts = parts[2:]
    if parts and parts[0] == "time":
        parts = parts[1:]
    if len(parts) < 2:
        return None
    redirect, rest, k = [], parts[2:], 0
    while k < len(rest):
        tok = rest[k]
        m = re.match(r"^(&>>|&>|>>|1>|2>|>)(\S+)$", tok)
        if tok in ("2>&1", ">&2", "1>&2"):
            k += 1
        elif m:
            redirect.append((m.group(1), m.group(2)))
            k += 1
        elif tok in ("&>>", "&>", ">>", "1>", "2>", ">") and k + 1 < len(rest):
            redirect.append((tok, rest[k + 1]))
            k += 2
        else:
            return None
    if not is_final_run_command(shlex.join(parts[:2]), root, script, python):
        return None
    out = {"timeout_s": timeout_s, "redirect": redirect, "filter": " | ".join(pipes[1:]) or None,
           "after": "; ".join(after) or None}
    if force:
        out["force"] = True
    return out


def walk_to_json(w: "_am.WalkResult") -> dict:
    return {"files": {k: list(v) for k, v in w.files.items()}, "truncated": w.truncated,
            "symlinked_dirs": list(w.symlinked_dirs), "partial_dirs": list(w.partial_dirs)}


def walk_from_json(d: dict) -> "_am.WalkResult":
    w = _am.WalkResult()
    w.files = {k: tuple(v) for k, v in (d.get("files") or {}).items()}
    w.truncated = d.get("truncated")
    w.symlinked_dirs = list(d.get("symlinked_dirs") or [])
    w.partial_dirs = list(d.get("partial_dirs") or [])
    return w


def _walk_whole(w: dict) -> Optional[str]:
    """Why a recorded walk did not list the run directory whole; None when it did."""
    if w.get("truncated"):
        return str(w["truncated"])
    if w.get("partial_dirs"):
        return f"the directory {w['partial_dirs'][0]} has more entries than the walk lists"
    if w.get("symlinked_dirs"):
        return f"the symlinked directory {w['symlinked_dirs'][0]} is not walked"
    return None


def read_stream(path, cap: int = STREAM_CAP) -> str:
    """A stream file's text, or its first and last `cap // 2` bytes with a note between them when it is longer.
    Raises OSError when the file cannot be read."""
    p = Path(path)
    size = p.stat().st_size
    with open(p, "rb") as fh:
        if size <= cap:
            return fh.read().decode("utf-8", "replace")
        head = fh.read(cap // 2)
        fh.seek(size - cap // 2)
        tail = fh.read()
    return (head.decode("utf-8", "replace") + f"\n[... {size - cap} bytes of output not read ...]\n"
            + tail.decode("utf-8", "replace"))


def execute(argv: list, root: Path, script: Path, python: str, env: dict, logs_dir: Path, out_dir: Path,
            timeout: float, step_number: int, attempt: int, by: str,
            on_start: Optional[Callable[[int], None]] = None,
            kill: Optional[Callable[[int], None]] = None) -> dict:
    """Run `argv` (the engine's command for the step's script, possibly inside a sandbox wrapper) in `root` with
    stdout and stderr kept apart, as the executor runs it; record the run in `logs/step_N_final_run.json` and return
    the record, with `record_sha256`, the digest of the file as written. `by` says who asked for the run ("model"
    or "loop"). Never raises for a failure of the script."""
    root = Path(root).resolve()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = Path(logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)
    k = 1
    while (out_dir / f"final_run_{k}.stdout").exists():
        k += 1
    out_path, err_path = out_dir / f"final_run_{k}.stdout", out_dir / f"final_run_{k}.stderr"
    out_path.touch()
    sha = script_sha256(script) or ""
    started_ns = _am.attempt_start_ns(logs_dir)
    before = _am.snapshot_tree(root)
    timed_out = False
    t0 = time.time()
    with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
        try:
            proc = subprocess.Popen(argv, cwd=str(root), stdout=fo, stderr=fe, stdin=subprocess.DEVNULL,
                                    start_new_session=True, env=env)
        except OSError as e:
            fe.write(f"the script could not be started: {e}\n".encode())
            proc = None
        if proc is not None:
            if on_start is not None:
                on_start(proc.pid)
            try:
                rc = proc.wait(timeout=max(1, int(timeout)))
            except subprocess.TimeoutExpired:
                timed_out = True
                if kill is not None:
                    kill(proc.pid)
                else:
                    proc.kill()
                rc = proc.wait()
        else:
            rc = 127
    wall = time.time() - t0
    after = _am.snapshot_tree(root)
    skipped = tree_signature(root)
    changed_during = script_sha256(script) != sha
    # What the run itself wrote under codebase/ is part of its result: the state to compare with later is the one
    # it left, not the one it started from.
    others = codebase_hashes(Path(script).parent, script)
    written, hashed = [], 0
    for f in _am.diff_snapshots(before, after, started_ns):
        entry = {"path": f["path"], "bytes": f["bytes"], "modified": f["modified"], "change": f["change"]}
        if f["bytes"] <= _HASH_MAX_BYTES and hashed + f["bytes"] <= _HASH_TOTAL_MAX:
            entry["sha256"] = sha256_file(root / f["path"])
            hashed += f["bytes"]
        written.append(entry)
    rec = {
        "version": RECORD_VERSION, "step_number": step_number, "attempt": attempt, "by": by,
        "argv_python": python, "env_digest": env_digest(env or {}),
        "script": str(Path(script).relative_to(root)) if Path(script).is_relative_to(root) else str(script),
        "script_sha256": sha, "codebase_sha256": others, "script_changed_during_run": changed_during,
        "returncode": rc, "timed_out": timed_out, "timeout_s": int(timeout), "wall_s": round(wall, 3),
        "started_ns": started_ns, "ended": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stdout_path": str(out_path), "stderr_path": str(err_path),
        "stdout_bytes": out_path.stat().st_size, "stderr_bytes": err_path.stat().st_size,
        "stdout_sha256": sha256_file(out_path), "stderr_sha256": sha256_file(err_path),
        "written": written, "inputs_read": None, "skipped_signature": skipped,
        "walk_before": walk_to_json(before), "walk_after": walk_to_json(after),
    }
    data = json.dumps(rec).encode("utf-8", "surrogateescape")
    rec["record_sha256"] = hashlib.sha256(data).hexdigest()
    try:
        path = record_path(logs_dir, step_number)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError:
        rec["record_sha256"] = None
    return rec


def tee_targets(filter_text: Optional[str]) -> list:
    """The files a display pipeline writes with `tee` (`| tee run.log`, `| tee -a a.log b.log`)."""
    out: list = []
    for part in (filter_text or "").split("|"):
        try:
            words = shlex.split(part)
        except ValueError:
            continue
        if words and words[0] == "tee":
            out += [w for w in words[1:] if not w.startswith("-")]
    return out


def absorb_stream_outputs(rec: dict, root, script, logs_dir, step_number, paths: list) -> dict:
    """Files the command that asked for run `rec` wrote from its own output streams after the run (its `>` and `2>`
    targets, its `tee` files), so that they do not make the run look changed. When the run directory and
    `codebase/` differ from what the record saw at the end of the run only by those files, the record takes their
    present state (`walk_after`, `skipped_signature`, `codebase_sha256`), lists them in `stream_outputs`
    ([{"path", "bytes", "sha256"}]), and is written again with its new `record_sha256` (`rec` is updated in place).
    A later change of one of them changes the run directory as any other file does. Returns {"absorbed": [paths]},
    {"absorbed": []} when none is in the run directory, or {"not_absorbed": why}."""
    root = Path(root).resolve()
    rels = []
    for p in paths:
        try:
            q = (root / p).resolve() if not Path(p).is_absolute() else Path(p).resolve()
            rels.append(str(q.relative_to(root)))
        except (ValueError, OSError):
            continue
    rels = sorted(set(rels))
    if not rels:
        return {"absorbed": []}
    after = rec.get("walk_after") or {}
    then = {k: tuple(v) for k, v in (after.get("files") or {}).items()}
    now = _am.snapshot_tree(root)
    changed = set(now.files) ^ set(then) | {k for k in now.files if now.files[k] != then.get(k)}
    if not changed <= set(rels):
        return {"not_absorbed": "other files changed as well: " + ", ".join(sorted(changed - set(rels))[:3])}
    script = Path(script)
    now_code = codebase_hashes(script.parent, script)
    then_code = rec.get("codebase_sha256") or {}
    code_changed = set(now_code) ^ set(then_code) | {k for k in now_code if now_code[k] != then_code.get(k)}
    code_rels = {r[len("codebase/"):] for r in rels if r.startswith("codebase/")}
    if not code_changed <= code_rels:
        return {"not_absorbed": "a file under codebase/ changed as well: " + sorted(code_changed - code_rels)[0]}
    outputs = []
    for r in rels:
        f = root / r
        if f.is_file():
            outputs.append({"path": r, "bytes": f.stat().st_size, "sha256": sha256_file(f)})
    rec.pop("record_sha256", None)
    rec.update(walk_after=walk_to_json(now), skipped_signature=tree_signature(root), codebase_sha256=now_code,
               stream_outputs=list(rec.get("stream_outputs") or []) + outputs)
    data = json.dumps(rec).encode("utf-8", "surrogateescape")
    rec["record_sha256"] = hashlib.sha256(data).hexdigest()
    try:
        path = record_path(logs_dir, step_number)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError as e:
        rec["record_sha256"] = None
        return {"not_absorbed": f"the record could not be written ({e})"}
    return {"absorbed": [o["path"] for o in outputs]}


def succeeded(rec: Optional[dict]) -> bool:
    return bool(rec) and rec.get("returncode") == 0 and not rec.get("timed_out") \
        and not rec.get("script_changed_during_run")


def still_current(rec: Optional[dict], root, script_text: Optional[str] = None, script: Optional[Path] = None,
                  strict: bool = True) -> tuple:
    """(True, "") when nothing the run depends on is shown to have changed since it ended; else (False, the first
    difference found). `strict` (the executor's reuse) also requires the run directory to be comparable whole;
    without it (the loop's stop rule), what cannot be compared counts as unchanged. `script_text` is the script the
    caller is about to run (the executor's); without it the file at `script` is read."""
    if not rec or rec.get("version") != RECORD_VERSION:
        return False, "no final run is recorded"
    root = Path(root).resolve()
    script = Path(script) if script is not None else root / rec.get("script", "")
    if script_text is None:
        if not is_regular(script):
            return False, "the script no longer exists as a regular file"
        script_text = script.read_text(errors="surrogateescape")
    if sha256_text(script_text) != rec.get("script_sha256"):
        return False, "the script changed after the run"
    now_code = codebase_hashes(script.parent, script)
    then_code = rec.get("codebase_sha256") or {}
    special = next((k for k, v in now_code.items() if str(v).startswith(SPECIAL)), None)
    if strict and special:
        return False, f"codebase/{special} cannot be compared ({now_code[special][len(SPECIAL):]})"
    if "<incomplete>" in now_code or "<incomplete>" in then_code:
        if strict:
            return False, "codebase/ holds too many files to compare"
    elif now_code != then_code:
        diff = sorted(set(now_code) ^ set(then_code)) or sorted(k for k in now_code if now_code[k] != then_code[k])
        return False, f"a file under codebase/ was added, removed or changed after the run ({diff[0]})"
    after = rec.get("walk_after") or {}
    now = _am.snapshot_tree(root)
    then = {k: tuple(v) for k, v in (after.get("files") or {}).items()}
    if now.files != then:
        changed = sorted(set(now.files) ^ set(then)) or sorted(k for k in now.files if now.files[k] != then.get(k))
        return False, f"the run directory changed after the run ({', '.join(changed[:3])}" + \
            (" ..." if len(changed) > 3 else "") + ")"
    sig_then = rec.get("skipped_signature") or {}
    sig_now = tree_signature(root)
    if sig_then.get("digest") and sig_now.get("digest") and sig_then["digest"] != sig_now["digest"] \
            and sig_then.get("complete") and sig_now.get("complete"):
        return False, "files the manifest walk does not list (hidden, tracker or cache directories, large " \
                      "directories) changed after the run"
    if strict:
        whole = _walk_whole(rec.get("walk_before") or {}) or _walk_whole(after) or _walk_whole(walk_to_json(now))
        if whole:
            return False, f"the run directory cannot be compared whole ({whole})"
        if not (sig_then.get("complete") and sig_now.get("complete")):
            return False, "the run directory cannot be compared whole (" + \
                str(sig_now.get("why") or sig_then.get("why") or "no digest") + ")"
        if sig_then.get("digest") != sig_now.get("digest"):
            return False, "files the manifest walk does not list changed after the run"
        named = names_scratch(script.parent, script)
        if named:
            return False, f"{named} names a scratch directory, whose files are not compared"
    return True, ""


def load(logs_dir, step_number) -> tuple:
    """(record, sha256 of the file's bytes) or (None, None)."""
    try:
        data = record_path(logs_dir, step_number).read_bytes()
        return json.loads(data), hashlib.sha256(data).hexdigest()
    except (OSError, ValueError):
        return None, None


def reusable(rec: Optional[dict], root, script_text: str, python: str, offer: Optional[dict] = None,
             record_digest: Optional[str] = None, env: Optional[str] = None) -> tuple:
    """(True, "") when the executor may take `rec` as its run of `script_text`; else (False, why not). `offer` is
    what the engine carried in graph state from the loop (`summary`); `record_digest` the hash of the record file as
    read; `env` the digest of the environment the executor would give the script."""
    if not rec:
        return False, "no final run is recorded"
    if offer is not None:
        if not offer.get("record_sha256") or offer.get("record_sha256") != record_digest:
            return False, "the record on disk is not the one the loop wrote"
        for k in ("attempt", "script_sha256", "stdout_sha256", "stderr_sha256"):
            if offer.get(k) != rec.get(k):
                return False, f"the record on disk does not match the loop's ({k})"
    for k in ("stdout", "stderr"):
        p = rec.get(f"{k}_path")
        if not p or sha256_file(p) is None or sha256_file(p) != rec.get(f"{k}_sha256"):
            return False, f"the recorded {k} is missing or was changed"
    if rec.get("returncode") != 0 or rec.get("timed_out"):
        return False, f"the recorded run did not succeed (exit code {rec.get('returncode')})"
    if rec.get("script_changed_during_run"):
        return False, "the script changed while the recorded run was going on"
    if rec.get("argv_python") != python:
        return False, "the recorded run used another interpreter"
    if env is not None and rec.get("env_digest") != env:
        return False, "the recorded run had another environment than the executor would give the script"
    return still_current(rec, root, script_text=script_text, strict=True)


def manifest_walks(rec: dict) -> tuple:
    """(walk before, walk after, start time) of the recorded run, for `attempt_manifest.build`."""
    return walk_from_json(rec.get("walk_before") or {}), walk_from_json(rec.get("walk_after") or {}), \
        int(rec.get("started_ns") or 0)


def summary(rec: Optional[dict]) -> Optional[dict]:
    """The small part of a record that rides in graph state and in the loop's result, with the digests the
    executor checks the files on disk against."""
    if not rec:
        return None
    return {k: rec.get(k) for k in ("step_number", "attempt", "by", "returncode", "timed_out", "wall_s",
                                    "script_sha256", "ended", "record_sha256", "stdout_sha256", "stderr_sha256")}
