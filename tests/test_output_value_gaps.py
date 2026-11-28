"""Numbers a step wrote under one key name, orders of magnitude apart, shown to the
step evaluator.

The incident it answers: the last engineer step of a run assembled an answer file from
two earlier steps. Two branches of the file held estimates of one quantity, eleven
orders of magnitude apart (one step had left a factor out), and every step verdict was
"fulfilled": each step had been judged on its own output.

There is no node that assembles a run's answer, so the comparison is made in the step
evaluator's prompt of every engineer step, on the JSON files the attempt wrote, with no
model call. Pinned down here:
  (1) the incident structure is found; the factor is stated; a gap below 1000 is not;
  (2) structures that share key names without sharing a quantity give no finding:
      statistic keys under different quantities, bin labels of a series, a spread
      inside one branch, a histogram that falls smoothly;
  (3) the scan reads only the JSON files of the attempt's manifest, is bounded and
      never raises;
  (4) the finding reaches the evaluator's prompt of the assembling step, labelled as
      produced by code, refuses nothing by itself and is written to logs/.

No network.

Run:
    python -m pytest -q tests/test_output_value_gaps.py
"""

import json
import os
import sys
import textwrap
import types

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Step
from cmbagent_lg.self_debug import nodes as sd_nodes
from cmbagent_lg.self_debug import output_value_gaps as og
from cmbagent_lg.self_debug.prompts import render_output_value_facts, step_evaluator_instructions
from cmbagent_lg.self_debug.schemas import EngineerResponse, ExecutionVerdict, StepVerdict

SECTION = "----- NUMBERS IN THE FILES THIS ATTEMPT WROTE -"
LABEL = "PRODUCED BY CODE: not by you, and not by any reviewer."

# Two routes to one quantity, per item and per bin; `share` is a second field of route_a.
ANSWER = {
    "route_a": {item: {b: {"amplitude": v * 1e10 * k, "share": 0.9 - 0.1 * k}
                       for k, b in enumerate(("b800", "b2000", "b3500"), start=1)}
                for item, v in (("item_1", 5.0), ("item_2", 4.3))},
    "route_b": {item: {b: {"amplitude": v * k}
                       for k, b in enumerate(("700-900", "1900-2100", "3400-3600"), start=1)}
                for item, v in (("item_1", 0.82), ("item_2", 0.70))},
    "notes": "assembled from the two earlier steps",
}


# ── (1) the incident structure ────────────────────────────────────────────────


def test_the_incident_structure_is_found():
    found = og.find_gaps(ANSWER)
    assert len(found) == 1, found
    f = found[0]
    assert f["name"] == "amplitude"
    assert f["high"]["keys"] == ["route_a"] and f["low"]["keys"] == ["route_b"]
    assert f["high"]["n"] == 6 and f["low"]["n"] == 6
    assert f["factor"] > 1e10
    line = og.render_facts([{"path": "answer.json", **f}])
    assert line == ("  - `answer.json`: the numbers stored as `amplitude` under `route_a` "
                    "(6 values, 4.3e+10 to 1.5e+11) and under `route_b` (6 values, 0.7 to 2.5) "
                    "differ by a factor of at least 1.7e+10.")


def test_the_threshold_is_a_factor_of_one_thousand():
    assert og.GAP_FACTOR == 1e3

    def doc(ratio):
        return {"route_a": {"amplitude": 2.0 * ratio}, "route_b": {"amplitude": 2.0}}

    assert og.find_gaps(doc(999.0)) == []
    assert len(og.find_gaps(doc(1001.0))) == 1
    assert len(og.find_gaps(doc(-1.0e6))) == 1, "the sign does not hide a gap"
    assert og.find_gaps(doc(0.0)) == [], "a zero is not a magnitude"


def test_the_split_is_reported_at_the_depth_where_the_branches_part():
    doc = {run: {"direct": {"amount": 3.0e12 * k}, "summed": {"amount": 3.1 * k}}
           for k, run in enumerate(("run_a", "run_b"), start=1)}
    (f,) = og.find_gaps(doc)
    assert f["name"] == "amount" and f["high"]["keys"] == ["direct"] and f["low"]["keys"] == ["summed"]


# ── (2) shared names, different quantities ────────────────────────────────────


def test_statistic_keys_under_different_quantities_are_not_compared():
    doc = {"width": {"value": 2.0, "error": 0.1}, "height": {"value": 9.0e6, "error": 4.0e4},
           "duration": {"mean": 3.0e-7, "std": 1.0e-8}, "size": {"mean": 12.0, "std": 3.0}}
    assert og.find_gaps(doc) == []
    # The same quantity under two routes is still compared when its number sits under `value`.
    doc = {"route_a": {"width": {"value": 2.0}}, "route_b": {"width": {"value": 9.0e6}}}
    (f,) = og.find_gaps(doc)
    assert f["name"] == "width.value"


def test_bin_labels_of_a_series_are_not_names():
    bins = ("1250-1600", "1600-2000", "2000-2500")
    doc = {"ratio": {run: {b: 0.9 for b in bins} for run in ("run_a", "run_b")},
           "power": {run: {b: 2.0e-18 for b in bins} for run in ("run_a", "run_b")}}
    assert og.find_gaps(doc) == []
    doc = {"ratio": {"L500": 0.9, "L1000": 0.8}, "power": {"L500": 2e-10, "L1000": 1e-10}}
    assert og.find_gaps(doc) == []
    # A series of records is still read: the records' fields have names.
    doc = {"route_a": {"L500": {"power": 2e-10}, "L1000": {"power": 1e-10}},
           "route_b": {"L500": {"power": 2e3}, "L1000": {"power": 1e3}}}
    assert [f["name"] for f in og.find_gaps(doc)] == ["power"]


def test_a_spread_inside_one_branch_or_one_list_is_not_reported():
    assert og.find_gaps({"run": {"counts": [9.0e6, 4.0e5, 3.0e3, 12.0, 1.0]}}) == []
    assert og.find_gaps({"a": {"rate": 1.0e9}, "b": {"rate": 2.0e9}}) == []
    # One branch holds both ends of the gap: the structure does not explain it.
    doc = {"route_a": {"x": {"rate": 1.0e9}, "y": {"rate": 2.0}},
           "route_b": {"x": {"rate": 1.5e9}, "y": {"rate": 3.0}}}
    found = og.find_gaps(doc)
    assert [(f["high"]["keys"], f["low"]["keys"]) for f in found] == [(["x"], ["y"])]


def test_values_that_fall_smoothly_have_no_gap():
    doc = {f"group_{c}": {"count": 10.0 ** (7 - i)} for i, c in enumerate("abcdefgh")}
    assert og.find_gaps(doc) == []


def test_documents_that_are_not_records():
    for doc in (None, 3.0, "text", [], {}, [1.0, 1.0e9], {"a": None, "b": True, "c": "x"},
                {"a": {"v": float("nan")}, "b": {"v": float("inf")}}):
        assert og.find_gaps(doc) == []


# ── (3) the scan of an attempt's files ────────────────────────────────────────


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return {"path": rel, "bytes": len(text.encode()), "change": "new"}


def test_the_scan_reads_the_json_files_of_the_manifest_only(tmp_path):
    manifest = [
        _write(tmp_path, "answer.json", json.dumps(ANSWER)),
        _write(tmp_path, "data/table.csv", "amplitude\n1e10\n1\n"),
        _write(tmp_path, "data/broken.json", "{not json"),
        _write(tmp_path, "data/plain.json", json.dumps({"a": 1.0})),
    ]
    _write(tmp_path, "earlier.json", json.dumps(ANSWER))     # on disk, not written by this attempt
    found = og.scan_outputs(str(tmp_path), manifest)
    assert [(f["path"], f["name"]) for f in found] == [("answer.json", "amplitude")]
    # Nothing local to read (a remote run), nothing written, or nonsense: no finding.
    assert og.scan_outputs(str(tmp_path / "absent"), manifest) == []
    assert og.scan_outputs(None, manifest) == [] and og.scan_outputs(str(tmp_path), None) == []
    assert og.scan_outputs(str(tmp_path), ["x", {"bytes": 3}, {"path": 7}]) == []


def test_the_scan_is_bounded(tmp_path):
    big = _write(tmp_path, "big.json", json.dumps(ANSWER))
    big["bytes"] = og.MAX_FILE_BYTES + 1
    assert og.scan_outputs(str(tmp_path), [big]) == []
    many = [_write(tmp_path, f"f{i}.json", json.dumps(ANSWER)) for i in range(og.MAX_FILES + 4)]
    found = og.scan_outputs(str(tmp_path), many)
    assert len(found) == og.MAX_FINDINGS
    wide = {f"k{i}_{'x' * 80}": {"amplitude": 1.0 + i} for i in range(9)}
    (f,) = og.find_gaps({**wide, "other": {"amplitude": 1.0e9}})
    assert len(f["low"]["keys"]) == og.MAX_KEYS and f["low"]["more_keys"] == 9 - og.MAX_KEYS
    assert all(len(k) <= og.MAX_KEY for k in f["low"]["keys"])
    assert f" and {9 - og.MAX_KEYS} more (9 values" in og.render_facts([{"path": "a.json", **f}])


# ── (4) the step evaluator's prompt ───────────────────────────────────────────


STEP = Step(sub_task="Assemble the answer file from the results of the two earlier steps.",
            sub_task_agent="engineer",
            bullet_points=["Write `answer.json` with the keys `route_a`, `route_b` and `notes`.",
                           "Print the file."])
CTX = PlanContext(main_task="t")


def test_the_section_is_labelled_and_closes_the_prompt():
    found = [{"path": "answer.json", **g} for g in og.find_gaps(ANSWER)]
    base = step_evaluator_instructions(CTX, STEP, "written", [], [], code="print(1)")
    prompt = step_evaluator_instructions(CTX, STEP, "written", [], [], code="print(1)",
                                         output_value_findings=found)
    assert prompt.startswith(base.rstrip("\n")) and prompt.count(SECTION) == 1
    flat = " ".join(prompt.split(SECTION, 1)[1].split())
    assert flat.startswith(LABEL)
    assert "These differ by more than a factor of 1000:" in flat
    assert "the numbers stored as `amplitude` under `route_a`" in flat
    assert ("If the sub-task, the keys, the labels or the units present them as one quantity "
            "obtained by different routes, or as values meant to be compared, the gap is a "
            "finding to resolve or explain: NOT fulfilled unless stdout or the files account "
            "for it.") in flat
    assert "If they are different quantities that share a name, ignore this section." in flat
    assert "{output_value_facts}" not in prompt and "{entries}" not in prompt
    for nothing in (None, []):
        assert step_evaluator_instructions(CTX, STEP, "written", [], [], code="print(1)",
                                           output_value_findings=nothing) == base
    assert render_output_value_facts([]) == "" and SECTION not in base


def _graph_run(tmp_path, monkeypatch, code, verdicts):
    """The compiled self_debug graph with scripted models and the real executor."""
    from cmbagent_lg.self_debug.graph import graph

    prompts = []

    class _Proposer:
        def invoke(self, msgs, config=None):
            return types.SimpleNamespace(text=textwrap.dedent(code))

    class _Formatter:
        def with_structured_output(self, _schema):
            return self

        def invoke(self, msgs, config=None):
            return EngineerResponse(python_code=msgs[1].content, code_explanation="x")

    class _Critic:
        schema = None

        def with_structured_output(self, schema):
            self.schema = schema
            return self

        def invoke(self, msgs, config=None):
            if self.schema is ExecutionVerdict:
                return ExecutionVerdict(status="success")
            prompts.append(msgs[0].content)
            return verdicts[min(len(prompts), len(verdicts)) - 1]

    critic = _Critic()
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)
    monkeypatch.setattr(sd_nodes, "_proposer", lambda _c: _Proposer())
    monkeypatch.setattr(sd_nodes, "_formatter", lambda _c: _Formatter())
    monkeypatch.setattr(sd_nodes, "_critic", lambda _c: critic)
    ctx = PlanContext(main_task="t", enable_preflight=False, enable_intent_gate=False,
                      vlm_enabled=False, max_n_attempts=3)
    out = graph.invoke({"step": STEP, "step_number": 3, "work_dir": str(tmp_path)}, context=ctx)
    return out, prompts


def _assemble(a_file, b_file):
    return f"""
        import json
        a = json.load(open("{a_file}"))
        b = json.load(open("{b_file}"))
        answer = {{"route_a": a, "route_b": b, "notes": "assembled from the two earlier steps"}}
        json.dump(answer, open("answer.json", "w"), indent=1)
        print(json.dumps(answer)[:300])
    """


def test_the_assembling_step_is_shown_the_gap_between_two_earlier_steps(tmp_path, monkeypatch):
    """Two earlier steps each left a file; this step only joins them. Its evaluator reads,
    as a fact, that the two branches of the file it wrote are ten orders apart."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.json").write_text(json.dumps(ANSWER["route_a"]))
    (tmp_path / "data" / "b.json").write_text(json.dumps(ANSWER["route_b"]))
    reject = StepVerdict(fulfilled=False, unmet_requirements=["the two routes disagree"],
                         feedback="`amplitude` differs by ten orders between the routes.")
    out, prompts = _graph_run(tmp_path, monkeypatch, _assemble("data/a.json", "data/b.json"),
                              [reject, StepVerdict(fulfilled=True)])
    assert len(prompts) == 2 and all(SECTION in p for p in prompts)
    assert "`answer.json`: the numbers stored as `amplitude` under `route_a`" in prompts[0]
    # The module refuses nothing: the second verdict, "fulfilled", is accepted with the
    # same fact in its prompt.
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 2
    record = json.loads((tmp_path / "logs" / "step_3_evaluator_facts.json").read_text())
    assert record["attempt"] == 2 and record["unapplied_values"] == []
    assert [(g["path"], g["name"]) for g in record["output_value_gaps"]] == [("answer.json", "amplitude")]


def test_consistent_routes_leave_the_prompt_without_the_section(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.json").write_text(json.dumps(ANSWER["route_b"]))
    (tmp_path / "data" / "b.json").write_text(json.dumps(ANSWER["route_b"]))
    out, prompts = _graph_run(tmp_path, monkeypatch, _assemble("data/a.json", "data/b.json"),
                              [StepVerdict(fulfilled=True)])
    assert out["current_step_verdict"].fulfilled and SECTION not in prompts[0]
    assert not (tmp_path / "logs" / "step_3_evaluator_facts.json").exists()
