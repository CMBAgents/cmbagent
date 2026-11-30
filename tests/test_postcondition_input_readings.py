"""Inputs and kept files in the declared-output reading of `output_postcondition`.

The measured failure: in one benchmark series of ten "declared output not written" bounces,
nine were wrong. Seven named files the step was told to READ ("Read only the saved
artifacts: `data/a.npz` ...", "the table already saved in `data/a.npz`", "Use only persisted
artifacts ..."), one a file the step was told to KEEP ("Preserve existing Step 1 outputs
(`data/a.csv`, ...)") and one a path offered as one of two alternatives ("either update ...
in place or write corrected versions such as `data/b.json`"). In five of those steps the
engineer then rewrote the inputs it had been told to read.

The sentences below are the series' step texts with the sentence structure kept and the
nouns and file names replaced by neutral ones. The one right bounce of the series (a
backup copy the step was asked to create) must still be declared.

    PYTHONPATH=. python -m pytest tests/test_postcondition_input_readings.py
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.planning.schemas import Step
from cmbagent_lg.self_debug.output_postcondition import (
    missing_declared_outputs,
    read_step_paths,
)


def _step(sub_task, *bullets):
    return Step(sub_task=sub_task, sub_task_agent="engineer", bullet_points=list(bullets))


def _read(*bullets):
    r = read_step_paths(_step("do the step", *bullets))
    return r.declared, r.protected, sorted(r.unsure)


# ── (1) the wrong bounces of the series, one sentence each ──────────────────────

@pytest.mark.parametrize("bullet,declared,protected,unsure", [
    # A participle of a save verb with its own complement: the file is already on disk.
    ("From the rescaled reference table already saved in `data/base_table.npz`, evaluate "
     "the weighted index at the 14 required points; persist it to disk.", [], [], []),
    ("Read `data/base_table.npz`; do NOT recompute the table.", [], [], []),
    ("Prefer the diagnostics already saved in `data/results.json`.", [], [], []),
    # A read verb, then an attributive participle: "the saved artifacts".
    ("Work only from the saved Step 1 artifacts: `data/step1_tables.npz` and "
     "`data/step1_checks.json`.", [], [], []),
    ("Load only the saved artifacts: the final result bundle `data/bundle_final.npz`, its "
     "metadata `data/bundle_final_meta.json`, the preparation metadata `data/prep_meta.json`, "
     "and the exact list of groups.", [], [], []),
    ("Use only persisted artifacts for finalization: `answer.json`, `data/rebuild_results.npz`, "
     "`data/rebuild_checks.json`, `codebase/step_2.py` if present and only for reading "
     "descriptive details.", [], [], []),
    ("In `Validation`, name the saved artifacts used for final validation: `answer.json`, "
     "`data/rebuild_results.npz`, `data/rebuild_checks.json`, and `report.md`.", [], [], []),
    ("Read only saved artifacts: the updated `data/results.json`, the per-group result files "
     "such as `data/group_<name>.json`, and the original `data/summary.csv` if useful for "
     "cross-checking.", [], [], []),
    ("Read only the saved artifacts:\n* `data/group_values.npz` and `data/group_status.json`;",
     [], [], []),
    ("Compare recomputed values with the saved values in `data/results.json`.", [], [], []),
    # A source preposition after the save verb.
    ("It must be generated only from repaired `answer.json`, `data/rebuild_results.npz`, and "
     "`data/rebuild_checks.json`;", [], [], []),
    # A keep-type verb: the files are kept, not written.
    ("Preserve existing Step 1 outputs (`data/selected_points.csv`, `data/base_values.csv`, "
     "etc.).", [], ["data/selected_points.csv", "data/base_values.csv"], []),
    ("Keep the backup `data/results_backup.json` and keep `data/summary.csv` from the original "
     "step.", [], ["data/summary.csv"], []),
    ("Retain `data/a.json`.", [], ["data/a.json"], []),
    # One of two alternatives: neither declared nor protected.
    ("Persist the corrected results in a way that preserves the earlier outputs: either update "
     "the existing `data/group_*.json` files in place or write corrected versions such as "
     "`data/values.converged.json`, `data/ratios.converged.json`, and report which.",
     [], [], ["data/ratios.converged.json", "data/values.converged.json"]),
])
def test_an_input_a_kept_file_or_an_alternative_is_not_declared(bullet, declared, protected, unsure):
    assert _read(bullet) == (declared, protected, unsure)


# ── (2) what must stay declared ─────────────────────────────────────────────────

@pytest.mark.parametrize("bullet,declared", [
    # The right bounce of the series: a backup the step was asked to create.
    ("Create a backup copy of the current result file, e.g. `data/results_pre_check.json`, by "
     "copying, not moving.", ["data/results_pre_check.json"]),
    ("Persist the index, the points and metadata (provider, scale factor, mass range) to "
     "`data/weighted_index.npz` plus a sidecar `data/weighted_index.json`.",
     ["data/weighted_index.npz", "data/weighted_index.json"]),
    ("Write new files: `data/curve.csv`, `data/curve.json`, `data/curve_manifest.json`.",
     ["data/curve.csv", "data/curve.json", "data/curve_manifest.json"]),
    ("Save the generated figure to `data/fig.png`.", ["data/fig.png"]),
    ("Write the summary, computed from all runs, to `data/s.json`.", ["data/s.json"]),
    ("Save the results using the array writer to `data/x.npy`.", ["data/x.npy"]),
    ("Compute the ratio and write it to `data/r.json`, using the already saved `data/a.npz`.",
     ["data/r.json"]),
    ("Read the step 1 outputs `data/a.csv` and save `data/b.csv`.", ["data/b.csv"]),
    ("Outputs: `data/a.csv`, `data/b.json`.", ["data/a.csv", "data/b.json"]),
    ("The output is saved to `data/o.json`.", ["data/o.json"]),
    ("Results must be saved to `data/m.json`.", ["data/m.json"]),
    ("Produce the final table from `data/raw.csv` and save it to `data/final.csv`.",
     ["data/final.csv"]),
])
def test_an_output_stays_declared(bullet, declared):
    assert _read(bullet)[0] == declared


@pytest.mark.parametrize("bullet", [
    "Keep the results in `data/k.json`.",            # a destination, not a kept file
    "Keep a copy of `data/a.json` at `data/b.json`.",  # a new file
])
def test_keep_with_a_destination_or_a_copy_protects_nothing(bullet):
    assert _read(bullet)[1] == []


# ── (3) the measured steps, whole ───────────────────────────────────────────────

READ_SAVED_INPUTS = _step(
    "From the rescaled reference table already saved in `data/base_table.npz`, evaluate the "
    "weighted index at the 14 required points; persist it to disk.",
    "Keep the script short (well under ~200 lines); no long comment blocks.",
    "Read `data/base_table.npz`; do NOT recompute the table. The file holds `k`, `points` and "
    "`table`.",
    "Persist the index, the points and metadata to `data/weighted_index.npz` plus a sidecar "
    "`data/weighted_index.json`.",
    "Print the index at four points and confirm they are finite. Do not touch `answer.json` here.",
)

KEEP_EARLIER = _step(
    "Rebuild the curve without the failing provider.",
    "Preserve existing Step 1 outputs (`data/selected_points.csv`, `data/base_values.csv`, etc.). "
    "Write new files: `data/curve.csv`, `data/curve.json`, `data/curve_manifest.json`.",
    "Save `data/curve.csv` with columns `x`, `value`, and diagnostics.",
)

BACKUP_STEP = _step(
    "Add diagnostics to the existing result file.",
    "Create a backup copy of the current result file, e.g. `data/results_pre_check.json`, by "
    "copying, not moving.",
    "Do not delete `data/results.json` or `data/summary.csv`.",
    "Prefer the diagnostics already saved in `data/results.json`.",
    "After updating the structure, write it atomically: write to a temporary file in the same "
    "directory, then rename it to `data/results.json`.",
    "Keep the backup `data/results_pre_check.json` and keep `data/summary.csv` from the original step.",
)


def test_the_input_is_read_and_the_output_still_declared():
    r = read_step_paths(READ_SAVED_INPUTS)
    assert r.declared == ["data/weighted_index.npz", "data/weighted_index.json"]
    assert (r.protected, r.unsure) == ([], {})


def test_the_kept_files_are_protected_and_the_new_ones_declared():
    r = read_step_paths(KEEP_EARLIER)
    assert r.declared == ["data/curve.csv", "data/curve.json", "data/curve_manifest.json"]
    assert r.protected == ["data/selected_points.csv", "data/base_values.csv"]
    assert r.protected_by["data/selected_points.csv"].startswith("Preserve existing")


def test_the_backup_step_still_declares_its_backup():
    r = read_step_paths(BACKUP_STEP)
    assert r.declared == ["data/results_pre_check.json"]
    assert r.protected == ["data/summary.csv"]
    # Written in one sentence, protected from deletion in another: neither.
    assert list(r.unsure) == ["data/results.json"]


def test_an_attempt_that_writes_only_its_outputs_is_not_bounced(tmp_path):
    """The bounce of the series: the attempt wrote the step's outputs and read its input.
    The input was reported as a declared output not written; now nothing is missing."""
    manifest = [{"path": "data/weighted_index.npz", "bytes": 10},
                {"path": "data/weighted_index.json", "bytes": 10}]
    assert missing_declared_outputs(READ_SAVED_INPUTS, str(tmp_path), manifest) == []
    # Without its real outputs the attempt is still bounced, for those only.
    assert missing_declared_outputs(READ_SAVED_INPUTS, str(tmp_path), []) == [
        "data/weighted_index.npz", "data/weighted_index.json"]
    assert missing_declared_outputs(BACKUP_STEP, str(tmp_path), []) == ["data/results_pre_check.json"]
