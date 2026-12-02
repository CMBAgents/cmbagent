"""The loop engineer's final run of a step's script, and the executor's use of it.

A loop step is not done until the step's script has been run as the engine runs it -- `python codebase/step_N.py`
from the run directory, with no arguments -- to the end with exit code 0. The loop records that run in
`logs/step_N_final_run.json` (`execute`):
- the hash of the script, and of every other script at the top level of `codebase/` (cross-step imports);
- the interpreter, the exit code, whether it timed out, the wall time;
- stdout and stderr, kept whole in files beside the record;
- the run directory as the executor's manifest walk sees it, before and after the run, and the files the run wrote
  with a hash of each (files over `_HASH_MAX_BYTES` by size and time only).
Files the script reads are not recorded: telling them apart needs an audit hook in the interpreter, which would
make the recorded run differ from the engine's.

The executor uses the record instead of running the script again (`reusable`) when all of these hold:
- `PlanContext.loop_trust_final_run` is on (the default);
- the run exited 0 without a timeout, with the engine's interpreter, and the script did not change while it ran;
- the script the executor is given has the recorded hash, and no other script at the top level of `codebase/` was
  added, removed or changed;
- the run directory, walked as the manifest walks it, is exactly as the run left it (no file added, removed or
  changed in size, mtime, ctime or inode), and both walks were complete.
It then builds the manifest from the two recorded walks (`manifest_walks`), so `output_postcondition`, the
evaluators, the step history and later steps read what a rerun would give them.

What this does not cover: files outside the run directory the script reads, which could change between the loop's
end and the executor; and the environment, which for the loop's run is its shell's (no secret variables, a
scratch HOME) and for the executor's run is the engine's.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from cmbagent_lg.self_debug import attempt_manifest as _am

RECORD_VERSION = 1
_HASH_MAX_BYTES = 256 * 1024 * 1024        # a written file larger than this is recorded by size and time only
_HASH_TOTAL_MAX = 2 * 1024 * 1024 * 1024   # bytes hashed per run at most
STREAM_CAP = 20 * 1024 * 1024              # bytes of stdout or stderr read back (head and tail halves)
_PYTHON_NAME = re.compile(r"^python(?:3(?:\.\d+)?)?$")


def record_path(logs_dir, step_number) -> Path:
    return Path(logs_dir) / f"step_{step_number}_final_run.json"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def sha256_file(p, limit: Optional[int] = None) -> Optional[str]:
    """The file's sha256, or None when it is unreadable or larger than `limit` bytes."""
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


def codebase_hashes(codebase: Path, script: Path) -> dict:
    """{name: sha256} of the scripts at the top level of `codebase/` other than the step's own."""
    out = {}
    try:
        for p in sorted(Path(codebase).glob("*.py")):
            if p.resolve() != Path(script).resolve() and p.is_file():
                out[p.name] = sha256_file(p)
    except OSError:
        pass
    return out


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


def read_stream(path, cap: int = STREAM_CAP) -> str:
    """A stream file's text, or its first and last `cap // 2` bytes with a note between them when it is longer."""
    p = Path(path)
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


def execute(argv: list, root: Path, script: Path, python: str, env: dict, logs_dir: Path, out_dir: Path,
            timeout: float, step_number: int, attempt: int, by: str,
            on_start: Optional[Callable[[int], None]] = None,
            kill: Optional[Callable[[int], None]] = None) -> dict:
    """Run `argv` (the engine's command for the step's script, possibly inside a sandbox wrapper) in `root` with
    stdout and stderr kept apart, as the executor runs it; record the run in `logs/step_N_final_run.json` and return
    the record. `by` says who asked for the run ("model" or "loop"). Never raises for a failure of the script."""
    root = Path(root).resolve()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = Path(logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)
    k = len(list(out_dir.glob("final_run_*.stdout"))) + 1
    out_path, err_path = out_dir / f"final_run_{k}.stdout", out_dir / f"final_run_{k}.stderr"
    script_text = Path(script).read_text(errors="surrogateescape") if Path(script).is_file() else ""
    sha = sha256_text(script_text)
    others = codebase_hashes(Path(script).parent, script)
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
    changed_during = sha256_file(script) != sha if Path(script).is_file() else True
    written, hashed = [], 0
    for f in _am.diff_snapshots(before, after, started_ns):
        entry = {"path": f["path"], "bytes": f["bytes"], "modified": f["modified"], "change": f["change"]}
        if f["bytes"] <= _HASH_MAX_BYTES and hashed + f["bytes"] <= _HASH_TOTAL_MAX:
            entry["sha256"] = sha256_file(root / f["path"])
            hashed += f["bytes"]
        written.append(entry)
    rec = {
        "version": RECORD_VERSION, "step_number": step_number, "attempt": attempt, "by": by,
        "argv_python": python, "script": str(Path(script).relative_to(root)) if Path(script).is_relative_to(root)
        else str(script), "script_sha256": sha, "codebase_sha256": others, "script_changed_during_run": changed_during,
        "returncode": rc, "timed_out": timed_out, "timeout_s": int(timeout), "wall_s": round(wall, 3),
        "started_ns": started_ns, "ended": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stdout_path": str(out_path), "stderr_path": str(err_path),
        "stdout_bytes": out_path.stat().st_size if out_path.exists() else 0,
        "stderr_bytes": err_path.stat().st_size if err_path.exists() else 0,
        "written": written, "inputs_read": None,
        "walk_before": walk_to_json(before), "walk_after": walk_to_json(after),
    }
    try:
        path = record_path(logs_dir, step_number)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, path)
    except OSError:
        pass
    return rec


def succeeded(rec: Optional[dict]) -> bool:
    return bool(rec) and rec.get("returncode") == 0 and not rec.get("timed_out") \
        and not rec.get("script_changed_during_run")


def still_current(rec: Optional[dict], root, script_text: Optional[str] = None,
                  script: Optional[Path] = None) -> tuple:
    """(True, "") when the script, the other scripts of `codebase/` and the run directory are as the recorded run
    left them; else (False, the first difference found). `script_text` is the script the caller is about to run
    (the executor's); without it the file at `script` is read."""
    if not rec or rec.get("version") != RECORD_VERSION:
        return False, "no final run is recorded"
    root = Path(root).resolve()
    script = Path(script) if script is not None else root / rec.get("script", "")
    if script_text is None:
        if not script.is_file():
            return False, "the script no longer exists"
        script_text = script.read_text(errors="surrogateescape")
    if sha256_text(script_text) != rec.get("script_sha256"):
        return False, "the script changed after the run"
    if codebase_hashes(script.parent, script) != (rec.get("codebase_sha256") or {}):
        return False, "another script in codebase/ was added, removed or changed after the run"
    after = rec.get("walk_after") or {}
    if after.get("truncated") or (rec.get("walk_before") or {}).get("truncated"):
        return False, "the run directory was too large to compare whole"
    now = _am.snapshot_tree(root)
    if now.truncated:
        return False, "the run directory is too large to compare whole"
    then = {k: tuple(v) for k, v in (after.get("files") or {}).items()}
    if now.files != then:
        changed = sorted(set(now.files) ^ set(then)) or sorted(k for k in now.files if now.files[k] != then.get(k))
        return False, f"the run directory changed after the run ({', '.join(changed[:3])}" + \
            (" ..." if len(changed) > 3 else "") + ")"
    return True, ""


def load(logs_dir, step_number) -> Optional[dict]:
    try:
        return json.loads(record_path(logs_dir, step_number).read_text())
    except (OSError, ValueError):
        return None


def reusable(rec: Optional[dict], root, script_text: str, python: str) -> tuple:
    """(True, "") when the executor may take `rec` as its run of `script_text`; else (False, why not)."""
    if not rec:
        return False, "no final run is recorded"
    if rec.get("returncode") != 0 or rec.get("timed_out"):
        return False, f"the recorded run did not succeed (exit code {rec.get('returncode')})"
    if rec.get("script_changed_during_run"):
        return False, "the script changed while the recorded run was going on"
    if rec.get("argv_python") != python:
        return False, "the recorded run used another interpreter"
    return still_current(rec, root, script_text=script_text)


def manifest_walks(rec: dict) -> tuple:
    """(walk before, walk after, start time) of the recorded run, for `attempt_manifest.build`."""
    return walk_from_json(rec.get("walk_before") or {}), walk_from_json(rec.get("walk_after") or {}), \
        int(rec.get("started_ns") or 0)


def summary(rec: Optional[dict]) -> Optional[dict]:
    """The small part of a record that rides in graph state and in the loop's result."""
    if not rec:
        return None
    return {k: rec.get(k) for k in ("step_number", "attempt", "by", "returncode", "timed_out", "wall_s",
                                    "script_sha256", "ended")}
