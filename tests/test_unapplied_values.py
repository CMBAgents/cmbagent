"""The static read that lists values a script computes and reports but never applies.

The incident it answers: a script stated the formula it implements in a saved metadata
entry, computed one of the formula's factors from three named constants, saved it and
printed it, and never multiplied the result by it. The run was clean and every step
verdict was "fulfilled".

Pinned down here:
  (1) the incident pattern (neutral names) is found, in its three forms: the factor as
      a dictionary entry, as a named value, as an expression inside a print;
  (2) common legitimate patterns give no finding: a factor that is applied, a constant
      passed to a function, used in an assert or a condition, loop counters, timing,
      statistics of data that are printed, a key that is read back, a dictionary handed
      to a function, integer counts, log-only values, strings, values that are
      reassigned;
  (3) the findings are bounded and the read never raises;
  (4) the findings reach the step evaluator's prompt in a section labelled as produced
      by code, they refuse no attempt, they are written to logs/, and a script with no
      finding leaves the prompt without the section.

No network.

Run:
    python -m pytest -q tests/test_unapplied_values.py
"""

import json
import os
import sys
import textwrap
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Step
from cmbagent_lg.self_debug import nodes as sd_nodes
from cmbagent_lg.self_debug import unapplied_values as uv
from cmbagent_lg.self_debug.prompts import render_script_facts, step_evaluator_instructions
from cmbagent_lg.self_debug.schemas import EngineerResponse, ExecutionVerdict, StepVerdict

SECTION = "----- FACTS FROM A STATIC READ OF THE SCRIPT -"
LABEL = "PRODUCED BY CODE: not by you, and not by any reviewer."


def _find(src):
    return uv.find_unapplied(textwrap.dedent(src))


# The incident, with neutral names: the factor is stated in the saved formula, stored
# under a key, printed, and absent from the line that computes the result.
INCIDENT = """
    import json
    import numpy as np

    RATE = 6.5e-25
    UNIT = 510998.95
    SPAN = 3.0e24
    N_NODES = 32

    def integrate(table, n):
        x = np.linspace(0.0, 1.0, n)
        return float(np.sum(table(x)) / n)

    def main():
        results = {"values": {}, "conventions": {
            "formula": "total = (rate/unit)^2 * span^2 * integral of the table",
            "scale": (RATE / UNIT) ** 2 * SPAN ** 2,
            "span_sq": SPAN ** 2,
        }}
        for name in ("a", "b"):
            total = integrate(np.cos, N_NODES)
            results["values"][name] = {"total": total}
            print("%s total=%.6e" % (name, total))
        with open("data/results.json", "w") as fh:
            json.dump(results, fh)
        print("scale (rate/unit)^2 * span^2 = %.6e" % ((RATE / UNIT) ** 2 * SPAN ** 2))

    main()
"""


# ── (1) the incident pattern ──────────────────────────────────────────────────


def test_the_incident_pattern_is_found():
    found = _find(INCIDENT)
    assert len(found) == 1, found
    f = found[0]
    assert f["label"] == "scale"
    assert f["expression"] == "(RATE / UNIT) ** 2 * SPAN ** 2"
    assert [n["name"] for n in f["names"]] == ["RATE", "UNIT", "SPAN"]
    assert [n["line"] for n in f["names"]] == [5, 6, 7]
    # The saved entry and the print; `span_sq` is covered by the larger finding.
    assert f["lines"] == [17, 26]
    line = uv.render_facts(found)
    assert line == ("  - computed, printed or saved, never used in a result: `scale` = "
                    "`(RATE / UNIT) ** 2 * SPAN ** 2` (lines 17, 26). `RATE` (line 5), `UNIT` "
                    "(line 6) and `SPAN` (line 7) enter no other computation of the script.")


def test_the_same_script_with_the_factor_applied_has_no_finding():
    fixed = INCIDENT.replace("return float(np.sum(table(x)) / n)",
                             "return (RATE / UNIT) ** 2 * SPAN ** 2 * float(np.sum(table(x)) / n)")
    assert fixed != INCIDENT
    assert _find(fixed) == []


def test_a_named_factor_that_is_only_printed_and_saved():
    found = _find("""
        import json
        A = 2.5e-3
        B = 40.0
        scale = A * B ** 2
        data = [1.0, 2.0, 3.0]
        total = sum(data)
        json.dump({"scale": scale, "total": total}, open("out.json", "w"))
        print(f"scale = {scale:.3e}, total = {total}")
    """)
    assert len(found) == 1
    assert found[0]["label"] == "scale" and found[0]["expression"] == "A * B ** 2"
    assert {n["name"] for n in found[0]["names"]} == {"A", "B", "scale"}


def test_an_expression_that_exists_only_inside_a_print():
    found = _find("""
        K = 1.5e3
        W = 0.25
        values = [1.0, 2.0]
        print("mean", sum(values) / len(values))
        print("conversion = %g" % (K / W))
    """)
    assert len(found) == 1 and found[0]["label"] is None
    assert found[0]["expression"] == "K / W" and found[0]["lines"] == [6]


def test_a_factor_stored_by_subscript_and_by_update():
    assert [f["label"] for f in _find("""
        A, B = 2.5, 4.0e3
        meta = {}
        meta["scale"] = A * B
        print(meta)
    """)] == ["scale"]
    assert [f["label"] for f in _find("""
        A = 2.5
        B = 4.0e3
        meta = {}
        meta.update({"scale": float(A * B)})
        print(meta)
    """)] == ["scale"]


def test_a_chain_of_values_that_ends_in_a_print():
    found = _find("""
        A = 2.5
        B = 4.0
        half = A / B
        scale = half ** 2
        print("scale", scale)
        print(sum([1.0, 2.0]))
    """)
    assert {f["label"] for f in found} <= {"half", "scale"} and found
    assert {n["name"] for f in found for n in f["names"]} == {"A", "B", "half", "scale"}


def test_a_factor_written_from_literals_alone():
    found = _find("""
        scale = 6.5e-3 / 5.1e2
        print("scale", scale, "total", sum([1.0, 2.0]))
    """)
    assert [f["label"] for f in found] == ["scale"]
    assert [n["name"] for n in found[0]["names"]] == ["scale"]


# ── (2) legitimate patterns ───────────────────────────────────────────────────


@pytest.mark.parametrize("name, src", [
    ("a constant passed to a function", """
        import numpy as np
        TOL = 1.0e-3 * 2
        x = np.linspace(0.0, 1.0, 5)
        print("close:", np.allclose(x, x, rtol=TOL), "tol", TOL)
    """),
    ("a constant used in an assert", """
        EXPECTED = 0.5 * 3.0
        value = sum([0.5, 1.0])
        assert abs(value - EXPECTED) < 1e-9
        print("expected %g, got %g" % (EXPECTED, value))
    """),
    ("a constant used in a condition", """
        LIMIT = 2.0 ** 0.5
        value = sum([0.5, 1.0])
        if value > LIMIT:
            print("above", LIMIT)
        print({"limit": LIMIT * 1.0, "value": value})
    """),
    ("a loop counter and an accumulator", """
        count = 0
        total = 0.0
        for v in [1.0, 2.0, 3.0]:
            count += 1
            total = total + v * 2.0
        print("count", count, "total", total)
    """),
    ("timing", """
        import time
        t0 = time.time()
        s = sum(range(10))
        elapsed = time.time() - t0
        print("sum", s, "elapsed %.2f s" % (elapsed * 1000.0))
    """),
    ("statistics of data, printed and saved", """
        import json
        import numpy as np
        x = np.loadtxt("data/table.csv")
        mean, spread = float(np.mean(x)), float(np.std(x))
        ratio = mean / spread
        json.dump({"mean": mean, "ratio": ratio, "scaled": mean * 100.0}, open("o.json", "w"))
        print("mean %.3f ratio %.3f" % (mean, ratio))
    """),
    ("a key that is read back", """
        A = 2.5
        B = 4.0e3
        meta = {"scale": A * B}
        values = [v * meta["scale"] for v in (1.0, 2.0)]
        print(values, meta)
    """),
    ("a dictionary handed to a function", """
        A = 2.5
        B = 4.0e3

        def run(scale=1.0):
            return [v * scale for v in (1.0, 2.0)]

        params = {"scale": A * B}
        print(run(**params), params)
    """),
    ("a dictionary passed as an argument", """
        A = 2.5
        B = 4.0e3

        def run(cfg):
            return [v * list(cfg.values())[0] for v in (1.0, 2.0)]

        cfg = {"scale": A * B}
        print(run(cfg), cfg)
    """),
    ("integer counts", """
        N_GROUPS = 4
        N_BINS = 3
        print("expected entries: %d" % (N_GROUPS * N_BINS))
        print(sum([1.0, 2.0]))
    """),
    ("a value that only reaches a log call or an error message", """
        import logging
        A = 2.5
        B = 4.0e3
        logging.info("scale %g", A * B)
        value = sum([1.0, 2.0])
        if value < 0:
            raise ValueError("bad value for scale %g" % (A / B))
        print(value)
    """),
    ("strings and paths", """
        import os
        ROOT = "/in/run_a"
        NAME = "table" + "_v2"
        path = os.path.join(ROOT, NAME + ".csv")
        print("reading", path, {"path": ROOT + "/" + NAME})
    """),
    ("a name that is reassigned", """
        scale = 2.5 * 4.0
        scale = scale * 2.0
        print("scale", scale)
    """),
    ("a constant printed as it is", """
        RATE = 6.5e-25
        SEED = 42
        print("rate", RATE, {"rate": RATE, "seed": SEED})
        print(sum([1.0, 2.0]))
    """),
    ("constants that feed the result through a function default", """
        A = 2.5
        B = 4.0e3

        def run(values, scale=A * B):
            return [v * scale for v in values]

        print(run([1.0, 2.0]), "scale = %g" % (A * B))
    """),
    ("a name used in a module the script writes from a string", """
        import importlib, pathlib
        A = 2.5
        B = 4.0e3
        SOURCE = '''
        import math
        A = 2.5
        B = 4.0e3
        def run(values):
            return [v * A * B for v in values]
        '''
        pathlib.Path("helper_mod.py").write_text(SOURCE)
        helper = importlib.import_module("helper_mod")
        print(helper.run([1.0, 2.0]), {"scale": A * B})
    """),
    ("a restatement of a factor that is applied under another name", """
        RATE = 6.5e-3
        UNIT = 5.1e2

        def total(values):
            factor = RATE / UNIT
            return factor * sum(values)

        def report():
            ratio = RATE / UNIT
            print(f"rate / unit = {ratio:.6e}", {"expected": (RATE / UNIT) ** 2})

        print(total([1.0, 2.0]))
        report()
    """),
    ("metadata of the inputs", """
        import numpy as np
        x = np.loadtxt("data/table.csv")
        n_rows, n_cols = x.shape
        size_mb = x.nbytes / 1.0e6
        print({"rows": n_rows, "cols": n_cols, "size_mb": size_mb, "first": float(x[0, 0]) * 2.0})
    """),
])
def test_legitimate_patterns_give_no_finding(name, src):
    assert _find(src) == [], name


def test_one_use_in_a_computation_clears_the_name_but_not_the_others():
    found = _find("""
        A = 2.5
        B = 4.0e3
        C = 7.0
        values = [v * A for v in (1.0, 2.0)]
        print(values, "scale = %g" % (A * B * C))
    """)
    assert len(found) == 1 and found[0]["expression"] == "A * B * C"
    assert [n["name"] for n in found[0]["names"]] == ["B", "C"]


# ── (3) bounded, never raises ─────────────────────────────────────────────────


@pytest.mark.parametrize("code", [None, "", "   \n", "def broken(:\n", "x = (", "\x00"])
def test_a_script_that_cannot_be_read_gives_nothing(code):
    assert uv.find_unapplied(code) == []
    assert uv.render_facts(uv.find_unapplied(code)) == ""


def test_the_rendering_is_bounded():
    lines = ["import json"]
    for i in range(12):
        lines += [f"A{i} = {i + 1}.5", f"B{i} = {i + 2}.0e3"]
    lines.append("meta = {" + ", ".join(f'"k{i}": A{i} * B{i}' for i in range(12)) + "}")
    lines.append("print(meta)")
    found = uv.find_unapplied("\n".join(lines))
    assert len(found) == 12
    text = uv.render_facts(found)
    assert text.count("  - computed, printed or saved") == uv.MAX_FINDINGS
    assert text.splitlines()[-1] == f"  ({12 - uv.MAX_FINDINGS} more such expression(s) are not shown.)"
    long = uv.find_unapplied("A = 2.5\nprint(" + " + ".join(["A * 1.5"] * 12) + ")\nprint(1)")
    assert long and len(long[0]["expression"]) <= uv.MAX_EXPR
    many = {"label": "k", "expression": "A * B", "lines": list(range(1, 40)),
            "names": [{"name": f"N{i}", "line": i} for i in range(20)]}
    one = uv.render_facts([many])
    assert f"and {39 - uv.MAX_LINES} more)" in one and f"{20 - uv.MAX_NAMES} more enter" in one
    assert uv.render_facts(None) == "" and uv.render_facts([]) == ""


# ── (4) the step evaluator's prompt ───────────────────────────────────────────


STEP = Step(sub_task="Compute the total for each item and save it.", sub_task_agent="engineer",
            bullet_points=["Save the totals to `data/results.json`.", "Print each total."])
CTX = PlanContext(main_task="t")


def test_the_section_is_labelled_and_sits_between_the_code_and_stdout():
    found = _find(INCIDENT)
    prompt = step_evaluator_instructions(CTX, STEP, "a total=1.0", [], [], code=INCIDENT,
                                         script_findings=found)
    assert prompt.count(SECTION) == 1
    section = prompt.split(SECTION, 1)[1].split("----- SCRIPT STDOUT", 1)[0]
    flat = " ".join(section.split())
    assert flat.startswith(LABEL)
    assert "`scale` = `(RATE / UNIT) ** 2 * SPAN ** 2`" in flat
    assert "The parse reads names, not meaning" in flat
    assert prompt.index("----- EXECUTED CODE") < prompt.index(SECTION) < prompt.index("----- SCRIPT STDOUT")
    assert "{script_facts}" not in prompt and "{entries}" not in prompt


def test_no_finding_leaves_the_prompt_as_it_is():
    base = step_evaluator_instructions(CTX, STEP, "a total=1.0", [], [], code="print(1)")
    for findings in (None, []):
        assert step_evaluator_instructions(CTX, STEP, "a total=1.0", [], [], code="print(1)",
                                           script_findings=findings) == base
    assert SECTION not in base and "{script_facts}" not in base
    assert render_script_facts([]) == ""


def test_the_rules_the_section_refers_to_are_in_the_prompt():
    prompt = " ".join(step_evaluator_instructions(CTX, STEP, "x", [], [], code="print(1)").split())
    assert ("**Stated formula not applied.** Where the script, its comments, its printed output "
            "or the metadata it saves STATE the formula or procedure behind a reported number, "
            "check in the code that every factor and term stated there enters the computation "
            "of that number.") in prompt
    assert ("**Stated magnitude or relation contradicted.** Where the sub-task or the script "
            "states an expected order of magnitude for an output, or a relation its outputs "
            "must satisfy") in prompt
    # They sit with the data-integrity rules, before the negative-result rule, which names them.
    assert prompt.index("**Fit did not converge.**") < prompt.index("**Stated formula not applied.**")
    assert prompt.index("**Stated magnitude or relation") < prompt.index("**A NEGATIVE RESULT COMPLETES")
    assert ("left a stated factor out of its result, reported a value orders of magnitude from "
            "the one the sub-task states without explaining it") in prompt
    # Gated with the other data-integrity rules.
    off = step_evaluator_instructions(PlanContext(main_task="t", safe_loading=False), STEP, "x",
                                      [], [], code="print(1)")
    assert "Stated formula not applied" not in off


def _graph_run(tmp_path, monkeypatch, code, verdicts):
    """The compiled self_debug graph with scripted models and the real executor. Returns
    the final state and the step evaluator's prompts."""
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
    out = graph.invoke({"step": STEP, "step_number": 2, "work_dir": str(tmp_path)}, context=ctx)
    return out, prompts


RUNNABLE = """
    import json, os
    RATE = 6.5e-3
    SPAN = 3.0e2
    os.makedirs("data", exist_ok=True)
    totals = {"a": sum([1.0, 2.0]), "b": sum([3.0, 4.0])}
    json.dump({"totals": totals, "scale": RATE * SPAN ** 2}, open("data/results.json", "w"))
    print("totals", totals, "scale = %g" % (RATE * SPAN ** 2))
"""


def test_the_findings_reach_the_evaluator_and_refuse_nothing(tmp_path, monkeypatch):
    """One attempt, one evaluator call: the facts are in its prompt and in logs/, and a
    verdict of "fulfilled" is accepted as it is."""
    out, prompts = _graph_run(tmp_path, monkeypatch, RUNNABLE, [StepVerdict(fulfilled=True)])
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 1
    assert len(prompts) == 1 and SECTION in prompts[0]
    assert "`scale` = `RATE * SPAN ** 2`" in prompts[0]
    record = json.loads((tmp_path / "logs" / "step_2_evaluator_facts.json").read_text())
    assert record["attempt"] == 1 and record["output_value_gaps"] == []
    assert [f["label"] for f in record["unapplied_values"]] == ["scale"]
    # Not a message to the engineer: the record of the checks' messages is untouched.
    assert not out.get("deterministic_messages")


def test_a_rejection_that_uses_the_facts_goes_to_the_engineer_as_feedback(tmp_path, monkeypatch):
    reject = StepVerdict(fulfilled=False, unmet_requirements=["the scale is not applied"],
                         feedback="Multiply the totals by `scale`.")
    out, prompts = _graph_run(tmp_path, monkeypatch, RUNNABLE,
                              [reject, StepVerdict(fulfilled=True)])
    assert out["current_step_verdict"].fulfilled and out["attempts"] == 2
    assert "attempt 1: unmet — the scale is not applied" in prompts[1]


def test_a_script_with_no_finding_has_no_section_and_no_record(tmp_path, monkeypatch):
    applied = RUNNABLE.replace('sum([1.0, 2.0])', 'RATE * SPAN ** 2 * sum([1.0, 2.0])')
    out, prompts = _graph_run(tmp_path, monkeypatch, applied, [StepVerdict(fulfilled=True)])
    assert out["current_step_verdict"].fulfilled
    assert SECTION not in prompts[0]
    assert not (tmp_path / "logs" / "step_2_evaluator_facts.json").exists()


def test_a_failure_of_the_read_does_not_cost_the_verdict(tmp_path, monkeypatch):
    def boom(_code):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(uv, "find_unapplied", boom)
    out, prompts = _graph_run(tmp_path, monkeypatch, RUNNABLE, [StepVerdict(fulfilled=True)])
    assert out["current_step_verdict"].fulfilled and SECTION not in prompts[0]
