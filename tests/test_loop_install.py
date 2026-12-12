"""The loop engineer's `install` tool (`PlanContext.engineer_loop_install`): off by default and then absent from the
tools and the prompt; on, it resolves with pip against the installed environment, installs what is missing into the
run's package directory, logs each install, and refuses replacements, oversize installs, names off the allowed list
and anything that is not a plain requirement. The installs run pip for real, offline, on wheels built here."""
import base64
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from cmbagent_lg.context import PlanContext
from cmbagent_lg.self_debug import loop_engineer as L


@pytest.fixture(autouse=True)
def _local_execution(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


def _wheel(where: Path, name: str, version: str, requires=(), body: str = "") -> Path:
    """A minimal pure-Python wheel of distribution `name`, module `name`, that sets VERSION."""
    files = {f"{name}/__init__.py": f"VERSION = {version!r}\n{body}",
             f"{name}-{version}.dist-info/METADATA": "Metadata-Version: 2.1\n" f"Name: {name}\nVersion: {version}\n"
             + "".join(f"Requires-Dist: {r}\n" for r in requires),
             f"{name}-{version}.dist-info/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                                                  "Tag: py3-none-any\n"}
    record = f"{name}-{version}.dist-info/RECORD"
    lines = []
    for path, text in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=").decode()
        lines.append(f"{path},sha256={digest},{len(text.encode())}")
    lines.append(f"{record},,")
    files[record] = "\n".join(lines) + "\n"
    where.mkdir(parents=True, exist_ok=True)
    out = where / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(out, "w") as z:
        for path, text in files.items():
            z.writestr(path, text)
    return out


def _box(tmp_path, wheels=None, **cfg):
    ctx = PlanContext(main_task="t", engineer_mode="loop", engineer_loop_install=True,
                      engineer_loop_install_pip_args=["--no-index", "--find-links", str(wheels or tmp_path / "w")],
                      **cfg)
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    return L.Toolbox(run, run / "logs" / "out", "codebase/step_1.py", shell_timeout=120, shell_timeout_max=120,
                     packages=L.package_path(ctx, run), install=L.install_settings(ctx))


def _log(box):
    return [json.loads(x) for x in (box.logs_dir / "installs.jsonl").read_text().splitlines()]


# ── off by default ───────────────────────────────────────────────────────


def _facts():
    return {"script_path": "codebase/step_1.py", "scratch_dir": "codebase/step_1_scratch", "shell_timeout": 300,
            "shell_timeout_max": 1800, "max_lines": 2000, "max_kb": 50, "max_tool_calls": 100, "max_wall_min": 45}


def test_off_by_default_no_tool_no_directory_and_the_old_rule(tmp_path):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug.prompts import loop_engineer_instructions

    ctx = PlanContext(main_task="t", engineer_mode="loop")
    assert ctx.engineer_loop_install is False and L.package_path(ctx, tmp_path) is None
    box = L.Toolbox(tmp_path, tmp_path / "logs" / "out", "codebase/step_1.py", shell_timeout=20,
                    shell_timeout_max=30)
    names = [t.name for t in L.make_tools(box, L._Transcript(None), {"budget_reached": "", "repeated_call": ""})]
    assert names == ["shell", "read", "write", "edit", "grep", "glob"]
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["do it"])
    text = loop_engineer_instructions(ctx, step, "", _facts())
    assert ("- Python is `python` on the PATH. Do not install packages and do not fetch anything from the "
            "network.\n") in text
    assert "`install`" not in text
    assert "PYTHONPATH" not in L.loop_env(tmp_path, "/usr/bin/python3", tmp_path / "home")
    assert "Error" in box.install(["anything"])
    # Without the tool the shell is not policed for installers (the prompt alone forbids them, as before).
    assert "the command was not run" not in box.shell("echo pip install nothing")


def test_on_the_prompt_the_tool_and_the_environment(tmp_path):
    from cmbagent_lg.planning.schemas import Step
    from cmbagent_lg.self_debug.prompts import loop_engineer_instructions

    ctx = PlanContext(main_task="t", engineer_mode="loop", engineer_loop_install=True)
    step = Step(sub_task="Compute", sub_task_agent="engineer", bullet_points=["do it"])
    text = loop_engineer_instructions(ctx, step, "", _facts())
    assert "add it with `install`" in text and "Do not install packages" not in text
    assert "{packages_rule}" not in text
    box = _box(tmp_path)
    names = [t.name for t in L.make_tools(box, L._Transcript(None), {"budget_reached": "", "repeated_call": ""})]
    assert names[-1] == "install"
    pkg = tmp_path / "run" / L.PACKAGE_DIR_NAME
    assert box.packages == pkg.resolve()
    env = L.loop_env(tmp_path / "run", "/usr/bin/python3", tmp_path / "home", box.packages)
    assert env["PYTHONPATH"].split(":")[0] == str(pkg.resolve())
    other = PlanContext(main_task="t", engineer_loop_install=True, engineer_loop_package_dir=str(tmp_path / "elsewhere"))
    assert L.package_path(other, tmp_path / "run") == (tmp_path / "elsewhere").resolve()


def test_preflight_knows_the_run_can_install():
    from cmbagent_lg.self_debug import api_preflight as A

    assert A._can_install(PlanContext(main_task="t")) is False
    assert A._can_install(PlanContext(main_task="t", engineer_loop_install=True)) is True


@pytest.mark.parametrize("command", ["pip install numpy", "pip3 install x", "python -m pip install x",
                                     "cd /tmp && pip install x", "uv pip install x", "conda install x",
                                     "python3 -m pip download x"])
def test_the_shell_refuses_installers_when_the_tool_exists(tmp_path, command):
    assert "the command was not run" in _box(tmp_path).shell(command)


def test_the_shell_still_runs_pip_queries(tmp_path):
    assert "the command was not run" not in _box(tmp_path).shell("python -m pip --version")


# ── refusals before pip ──────────────────────────────────────────────────


@pytest.mark.parametrize("spec", ["https://example.org/x.whl", "./local", "git+https://github.com/a/b",
                                  "--index-url=http://x", "x; python_version>'3'", "x @ https://e/x.whl", ""])
def test_not_a_requirement(tmp_path, spec):
    out = _box(tmp_path).install([spec])
    assert out.startswith("Error")


def test_allowed_list(tmp_path):
    box = _box(tmp_path, engineer_loop_install_allow=["Good_Pkg"])
    out = box.install(["bad-pkg"])
    assert "not installable" in out and "good-pkg" in out


# ── real installs, offline ───────────────────────────────────────────────


def test_installs_with_dependencies_logs_and_is_importable(tmp_path):
    w = tmp_path / "w"
    _wheel(w, "tinya", "1.0", requires=["tinyb>=1"])
    _wheel(w, "tinyb", "1.0")
    box = _box(tmp_path)
    out = box.install(["tinya"])
    assert out.startswith("Installed"), out
    assert "tinya==1.0" in out and "tinyb==1.0" in out
    pkg = box.packages
    assert (pkg / "tinya" / "__init__.py").exists() and (pkg / "tinyb" / "__init__.py").exists()
    assert "1.0 1.0" in box.shell("python -c 'import tinya, tinyb; print(tinya.VERSION, tinyb.VERSION)'")
    rec = _log(box)[-1]
    assert rec["status"] == "installed" and rec["requested"] == ["tinya"]
    assert {p["name"] for p in rec["plan"]} == {"tinya", "tinyb"}
    # Asked again: nothing to do.
    again = box.install(["tinya"])
    assert again.startswith("Already installed"), again
    assert _log(box)[-1]["status"] == "satisfied"
    # The run directory's walks skip the package directory.
    assert not any(k.startswith(L.PACKAGE_DIR_NAME) for k in L.file_states(box.root))


def test_a_replacement_is_refused_unless_allowed(tmp_path):
    w = tmp_path / "w"
    _wheel(w, "tinyb", "1.0")
    _wheel(w, "tinyb", "2.0")
    box = _box(tmp_path)
    assert box.install(["tinyb==1.0"]).startswith("Installed")
    out = box.install(["tinyb==2.0"])
    assert out.startswith("Not installed") and "tinyb 1.0 -> 2.0" in out
    assert _log(box)[-1]["status"] == "refused_replace"
    box2 = _box(tmp_path, engineer_loop_install_replace=True)
    out = box2.install(["tinyb==2.0"])
    assert out.startswith("Installed") and "replacing tinyb 1.0 -> 2.0" in out, out
    infos = sorted(p.name for p in box2.packages.glob("tinyb-*.dist-info"))
    assert infos == ["tinyb-2.0.dist-info"]
    assert "2.0" in box2.shell("python -c 'import tinyb; print(tinyb.VERSION)'")


def test_an_install_over_the_size_cap_is_removed(tmp_path):
    _wheel(tmp_path / "w", "tinyc", "1.0", body="X = '" + "x" * 5000 + "'\n")
    box = _box(tmp_path, engineer_loop_install_max_mb=0.001)
    out = box.install(["tinyc"])
    assert out.startswith("Not installed") and "cap" in out
    assert not (box.packages / "tinyc").exists()
    assert _log(box)[-1]["status"] == "refused_size"


def test_an_unresolvable_requirement_returns_pips_error(tmp_path):
    (tmp_path / "w").mkdir()
    box = _box(tmp_path)
    out = box.install(["no-such-package-here"])
    assert out.startswith("Error: pip could not resolve")
    assert _log(box)[-1]["status"] == "resolve_failed"


def test_the_executor_runs_a_loop_step_with_the_package_directory(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cmbagent_lg.self_debug import nodes as N

    ctx = PlanContext(main_task="t", engineer_mode="loop", engineer_loop_install=True)
    codebase = tmp_path / "codebase"
    codebase.mkdir()
    monkeypatch.setattr(N, "_logs_dir", lambda state: tmp_path / "logs")
    _argv, env = N._run_policy(ctx, {}, 1, codebase / "step_1.py", tmp_path, codebase)
    assert env["PYTHONPATH"].split(":")[0] == str((tmp_path / L.PACKAGE_DIR_NAME).resolve())
    off = PlanContext(main_task="t", engineer_mode="loop")
    _argv, env = N._run_policy(off, {}, 1, codebase / "step_1.py", tmp_path, codebase)
    assert "PYTHONPATH" not in env


def test_pip_configuration_of_the_environment_does_not_redirect_the_install(tmp_path, monkeypatch):
    """A fleet that exports PIP_USER=1 (its user site read-only) or a pip.conf naming a target: the tool's pip calls
    ignore both (`pip --isolated` and no PIP_* variable), so the install still lands in the package directory."""
    w = tmp_path / "w"
    _wheel(w, "tinyd", "1.0")
    conf = tmp_path / "pip.conf"
    conf.write_text("[install]\ntarget = /nonexistent/elsewhere\nuser = true\n")
    monkeypatch.setenv("PIP_USER", "1")
    monkeypatch.setenv("PIP_TARGET", str(tmp_path / "wrong"))
    monkeypatch.setenv("PIP_CONFIG_FILE", str(conf))
    box = _box(tmp_path)
    out = box.install(["tinyd"])
    assert out.startswith("Installed"), out
    assert (box.packages / "tinyd" / "__init__.py").exists() and not (tmp_path / "wrong").exists()
    assert "PIP_USER" not in box._pip_env() and "PIP_CONFIG_FILE" not in box._pip_env()
    # the shell itself keeps the variables (they are the environment's, not the tool's)
    assert box._env().get("PIP_USER") == "1"
