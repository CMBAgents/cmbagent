"""Data packs (`cmbagent_lg/datapack/`, format v1, `PlanContext.data_pack`): loading and validating a pack (schema,
unique ids, files that exist, entry size, index budget, the library's module), the index, reading and searching
entries, the content hash and the import check; a malformed pack refused when the context is built; the index in
the system prompts of the planner, the replanners, the loop engineer and the researcher; the loop's `pack_read` and
`pack_search` tools, logged in its transcript and counted in its end record and the step's loop totals; the pack's
library first on the module search path of the loop's shell and of the executor's runs, never written to; the
run's records with the pack's name, version and content hash. And without a pack nothing changes: prompts, tools,
environments, end records, loop totals and run records are those of before. The test packs are made up. No
network, no model.

    PYTHONPATH=. python -m pytest tests/test_data_pack.py
"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cmbagent_lg import datapack as D
from cmbagent_lg import persistence
from cmbagent_lg.context import PlanContext
from cmbagent_lg.planning.schemas import Plan, Step
from cmbagent_lg.self_debug import loop_engineer as L


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CMBAGENT_LG_REMOTE_EXECUTOR", raising=False)


# ── a made-up pack ────────────────────────────────────────────────────────

ENTRIES = {
    "file-layout": ("Layout of the archive files", ["files", "layout"],
                    "before opening any file of the archive",
                    "# File layout\n\nEach shard is a table with one row per record.\n"
                    "The shard index is the last two digits of the file name.\n"),
    "units": ("Units and conventions of the columns", ["units", "conventions"],
              "before converting or comparing any column value",
              "# Units\n\nThe column `weight` is in grams, not kilograms.\n"
              "Timestamps count seconds since the start of the campaign.\n"),
    "missing-values": ("Missing values and sentinels", ["missing", "sentinel"],
                       "when a column holds negative or very large values",
                       "# Missing values\n\nA value of -999 marks a missing measurement; drop it before any mean.\n"),
}

LIB = '''"""Helpers for the archive."""

PACK_MARK = "helpers-v1"


def shard_of(name):
    """The shard index of a file name."""
    return int(str(name)[-2:])
'''


def make_pack(root: Path, entries=None, lib=True, known=True, extra=None, manifest=None) -> Path:
    import yaml

    entries = ENTRIES if entries is None else entries
    root.mkdir(parents=True, exist_ok=True)
    (root / "references").mkdir(exist_ok=True)
    rows = []
    for eid, (title, tags, when, text) in entries.items():
        (root / "references" / f"{eid}.md").write_text(text)
        rows.append({"id": eid, "title": title, "file": f"references/{eid}.md", "tags": tags, "when": when})
    doc = {"name": "sample-archive", "version": "1.2.0", "description": "A made-up archive of records, all shards",
           "data_root": "${SAMPLE_ROOT}/archive", "entries": rows}
    if lib:
        (root / "lib" / "archhelp").mkdir(parents=True, exist_ok=True)
        (root / "lib" / "archhelp" / "__init__.py").write_text(LIB)
        doc["lib"] = {"path": "lib", "import": "archhelp", "summary": "shard_of(name): the shard index of a file name"}
    if known:
        (root / "known_issues.md").write_text("# Known issues\n\n- 2026-12-01 (open): shard 07 has a duplicated row.\n")
        doc["known_issues"] = "known_issues.md"
    (root / "CHANGELOG.md").write_text("1.2.0: first version\n")
    doc.update(extra or {})
    (root / "pack.yaml").write_text(manifest if manifest is not None else yaml.safe_dump(doc, sort_keys=False))
    return root


@pytest.fixture
def pack_dir(tmp_path):
    return make_pack(tmp_path / "pack")


def problems_of(path) -> str:
    with pytest.raises(D.DataPackError) as e:
        D.load_pack(path)
    return str(e.value)


# ── loading and validating ────────────────────────────────────────────────


def test_a_valid_pack_loads(pack_dir):
    p = D.load_pack(pack_dir)
    assert (p.name, p.version, p.ids) == ("sample-archive", "1.2.0", ["file-layout", "units", "missing-values"])
    assert p.lib_dir == (pack_dir / "lib").resolve() and p.lib_import == "archhelp"
    assert p.known_issues == (pack_dir / "known_issues.md").resolve()
    assert p.entry("units").tags == ("units", "conventions")
    assert len(p.content_hash) == 64
    assert D.load_pack(pack_dir / "pack.yaml").content_hash == p.content_hash


def test_the_content_hash_is_the_packs_content_wherever_it_is(tmp_path):
    a = D.load_pack(make_pack(tmp_path / "a")).content_hash
    b = D.load_pack(make_pack(tmp_path / "b")).content_hash
    assert a == b
    (tmp_path / "b" / "lib" / "archhelp" / "__pycache__").mkdir()
    (tmp_path / "b" / "lib" / "archhelp" / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0")
    assert D.load_pack(tmp_path / "b").content_hash == a          # caches do not count
    (tmp_path / "b" / "references" / "units.md").write_text("changed\n")
    assert D.load_pack(tmp_path / "b").content_hash != a


@pytest.mark.parametrize("case, expect", [
    ("no_dir", "not a directory"),
    ("no_manifest", "no pack.yaml"),
    ("bad_yaml", "not valid YAML"),
    ("not_mapping", "must be a mapping"),
])
def test_an_unreadable_pack_is_refused(tmp_path, case, expect):
    d = tmp_path / "p"
    if case != "no_dir":
        d.mkdir()
    if case == "bad_yaml":
        (d / "pack.yaml").write_text("name: [unclosed\n")
    if case == "not_mapping":
        (d / "pack.yaml").write_text("- a\n- b\n")
    assert expect in problems_of(d)


def test_every_problem_of_a_manifest_is_named_at_once(tmp_path):
    entries = dict(ENTRIES)
    d = make_pack(tmp_path / "p", entries=entries, extra={"name": "Sample Archive", "version": "1.2",
                                                           "maintainer": "someone"})
    import yaml

    doc = yaml.safe_load((d / "pack.yaml").read_text())
    doc["entries"].append(dict(doc["entries"][0]))                              # duplicate id
    doc["entries"].append({"id": "gone", "title": "Gone", "file": "references/gone.md", "when": "never"})
    doc["entries"].append({"id": "outside", "title": "Out", "file": "../x.md", "when": "never"})
    doc["entries"].append({"id": "two-lines", "title": "T", "file": "references/units.md", "when": "a\nb"})
    doc["entries"].append({"id": "Bad_Id", "title": "T", "file": "references/units.md", "when": "w", "tgs": []})
    (d / "pack.yaml").write_text(yaml.safe_dump(doc))
    msg = problems_of(d)
    for expect in ("unknown key(s) maintainer", "name 'Sample Archive'", "version '1.2'", "entry 'file-layout': "
                   "duplicate id", "file references/gone.md does not exist", "file '../x.md' must be a relative path",
                   "entry 'two-lines': when must be one non-empty line", "id 'Bad_Id'", "unknown key(s) tgs"):
        assert expect in msg, (expect, msg)
    assert msg.startswith(f"data pack {d.resolve()} is malformed (")


def test_required_keys_lib_and_known_issues_are_checked(tmp_path):
    d = make_pack(tmp_path / "p", manifest="name: x\nversion: '1.0.0'\nentries: []\n")
    msg = problems_of(d)
    assert "missing key 'description'" in msg and "entries must be a non-empty list" in msg
    d = make_pack(tmp_path / "q", extra={"lib": {"path": "lib", "import": "nothere", "summary": "s"},
                                         "known_issues": "nope.md"})
    msg = problems_of(d)
    assert "module nothere is not in lib" in msg and "known_issues 'nope.md'" in msg
    d = make_pack(tmp_path / "r", extra={"lib": {"path": "nolib", "import": "archhelp"}})
    msg = problems_of(d)
    assert "lib: missing 'summary'" in msg and "path 'nolib' must be a directory" in msg
    entries = dict(ENTRIES, **{"known-issues": ("K", [], "w", "x\n")})
    assert "reserved" in problems_of(make_pack(tmp_path / "s", entries=entries))


def test_an_entry_over_the_size_limit_is_refused(tmp_path):
    entries = dict(ENTRIES, big=("Big", [], "w", "x" * (D.MAX_ENTRY_BYTES + 1)))
    assert "more than 20000 (split the topic)" in problems_of(make_pack(tmp_path / "p", entries=entries))
    entries = dict(ENTRIES, big=("Big", [], "w", "x" * D.MAX_ENTRY_BYTES))
    D.load_pack(make_pack(tmp_path / "q", entries=entries))


def test_an_index_over_its_budget_is_refused(tmp_path):
    entries = {f"topic-{i:03d}": (f"Topic number {i} of a long list of topics", [],
                                  "when the work reaches topic number %d and its neighbours" % i, "t\n")
               for i in range(60)}
    msg = problems_of(make_pack(tmp_path / "p", entries=entries))
    assert "the index" in msg and "more than 1500" in msg


def test_a_pack_holding_data_is_refused(tmp_path, monkeypatch):
    from cmbagent_lg.datapack import pack as P

    monkeypatch.setattr(P, "MAX_PACK_BYTES", 1000)
    d = make_pack(tmp_path / "p")
    (d / "table.bin").write_bytes(b"\0" * 2000)
    assert "not data" in problems_of(d)


# ── index, read, search, import check ─────────────────────────────────────


def test_the_index_lists_ids_titles_when_and_the_library(pack_dir):
    p = D.load_pack(pack_dir)
    text = D.index_text(p, "tools")
    assert text.startswith("----- DATA PACK: sample-archive 1.2.0 -----\nA made-up archive of records, all shards\n")
    for eid, (title, _, when, body) in ENTRIES.items():
        assert f"- `{eid}`: {title}; when: {when}" in text
        assert body.splitlines()[2] not in text                      # never the entries' text
    assert "`known-issues`" in text and "`import archhelp`" in text and "shard_of(name)" in text
    assert "`pack_read(id)`" in text and "`pack_search(query)`" in text
    assert "name its id in that step's bullet points" in D.index_text(p, "planner")
    assert "pack_read" not in D.index_text(p, "none")
    assert D.estimate_tokens(D.index_lines(p)) <= D.INDEX_MAX_TOKENS


def test_a_lib_summary_naming_an_entry_points_to_it(tmp_path):
    entries = dict(ENTRIES, **{"helpers-api": ("The helper functions", ["api"], "before calling a helper", "x\n")})
    d = make_pack(tmp_path / "p", entries=entries,
                  extra={"lib": {"path": "lib", "import": "archhelp", "summary": "helpers-api"}})
    assert "Its functions are documented in entry `helpers-api`." in D.index_text(D.load_pack(d))


def test_read_entry_caps_and_names_close_ids(pack_dir):
    p = D.load_pack(pack_dir)
    text, got = D.read_entry(p, "units")
    assert got == "units" and "grams, not kilograms" in text and text.startswith("# Units and conventions")
    text, got = D.read_entry(p, "unit")
    assert got is None and "Did you mean units?" in text and "file-layout" in text
    text, got = D.read_entry(p, "known-issues")
    assert got == "known-issues" and "duplicated row" in text
    text, got = D.read_entry(p, "file-layout", max_chars=40)
    assert got == "file-layout" and "more characters not shown" in text


def test_search_ranks_by_keywords_deterministically(pack_dir):
    p = D.load_pack(pack_dir)
    hits = D.search(p, "missing measurement sentinel")
    assert hits[0]["id"] == "missing-values" and "-999" in hits[0]["snippet"]
    assert D.search(p, "unit of the weight column")[0]["id"] == "units"
    assert D.search(p, "shard file name")[0]["id"] == "file-layout"
    assert D.search(p, "the of and") == [] and D.search(p, "zebra") == []
    assert D.search(p, "column values") == D.search(p, "column values")
    text, ids = D.search_text(p, "zebra")
    assert ids == [] and "No entry" in text
    text, ids = D.search_text(p, "missing")
    assert ids[0] == "missing-values" and "`pack_read(id)`" in text


def test_imports_module_reads_command_lines_and_sources():
    yes = ["import archhelp", "import os, archhelp", "import archhelp as h", "from archhelp import shard_of",
           "from archhelp.sub import x", "python -c 'import archhelp; print(1)'", "python -m archhelp",
           "x = importlib.import_module('archhelp')", "    import archhelp.sub"]
    no = ["import archhelpers", "from myarchhelp import x", "# archhelp is a module", "print('archhelp')", ""]
    assert all(D.imports_module(t, "archhelp") for t in yes)
    assert not any(D.imports_module(t, "archhelp") for t in no)
    assert not D.imports_module("import archhelp", None)


# ── PlanContext.data_pack ─────────────────────────────────────────────────


def test_the_context_validates_the_pack_when_it_is_built(pack_dir, tmp_path):
    assert PlanContext(main_task="t").data_pack is None
    assert PlanContext(main_task="t", data_pack="  ").data_pack is None
    assert PlanContext(main_task="t", data_pack=pack_dir).data_pack == str(pack_dir)
    bad = make_pack(tmp_path / "bad", extra={"version": "one"})
    with pytest.raises(ValueError) as e:
        PlanContext(main_task="t", data_pack=str(bad))
    assert isinstance(e.value, D.DataPackError) and "version 'one'" in str(e.value)
    with pytest.raises(ValueError):
        PlanContext(main_task="t", data_pack=3)


def test_the_cache_sees_a_changed_pack(pack_dir):
    a = D.cached_pack(pack_dir)
    assert D.cached_pack(pack_dir) is a
    (pack_dir / "references" / "units.md").write_text("new text of the entry, longer than before\n")
    b = D.cached_pack(pack_dir)
    assert b is not a and b.content_hash != a.content_hash


# ── prompts ───────────────────────────────────────────────────────────────


def _step(agent="engineer"):
    return Step(sub_task="Summarise the shards", sub_task_agent=agent, bullet_points=["count rows per shard"])


TOOL_FACTS = {"script_path": "codebase/step_1.py", "scratch_dir": "codebase/step_1_scratch", "shell_timeout": 120,
              "shell_timeout_max": 120, "max_lines": 2000, "max_kb": 50, "max_tool_calls": 100, "max_wall_min": 45}


def _prompts(ctx):
    from cmbagent_lg.deep_research.prompts import adaptive_replanner_instructions, step_redo_instructions
    from cmbagent_lg.planning.prompts import plan_reviewer_instructions, planner_instructions
    from cmbagent_lg.researcher.prompts import researcher_instructions
    from cmbagent_lg.self_debug.prompts import engineer_instructions, loop_engineer_instructions

    return {
        "planner": planner_instructions(ctx, ""),
        "plan_reviewer": plan_reviewer_instructions(ctx, "plan"),
        "replanner": adaptive_replanner_instructions(ctx),
        "redo": step_redo_instructions(ctx),
        "researcher": researcher_instructions(ctx, _step("researcher"), ""),
        "researcher_tools": researcher_instructions(ctx, _step("researcher"), "", pack_tools=True),
        "loop": loop_engineer_instructions(ctx, _step(), "", dict(TOOL_FACTS)),
        "engineer": engineer_instructions(ctx, _step(), ""),
    }


def test_without_a_pack_every_prompt_is_that_of_before(pack_dir):
    """The prompts with a pack are those without one plus the pack's block at one place; without one the block is
    "" (so the prompts are, byte for byte, the templates rendered as before)."""
    kw = dict(main_task="Count the rows", planner_append_instructions="Plan briefly.",
              researcher_append_instructions="Be short.")
    base = _prompts(PlanContext(**kw))
    assert base == _prompts(PlanContext(**kw, data_pack=None)) == _prompts(PlanContext(**kw, data_pack=""))
    assert all("DATA PACK" not in v and "pack_read" not in v for v in base.values())
    withp = _prompts(PlanContext(**kw, data_pack=str(pack_dir)))
    p = D.load_pack(pack_dir)
    blocks = {"planner": D.index_text(p, "planner"), "replanner": D.index_text(p, "planner"),
              "redo": D.index_text(p, "planner"), "researcher": D.index_text(p, "none"),
              "researcher_tools": D.index_text(p, "tools"), "loop": D.index_text(p, "tools")}
    for name, text in withp.items():
        if name not in blocks:                     # the reviewer and the one-shot engineer: unchanged
            assert text == base[name], name
            continue
        block = blocks[name]
        assert text.count(block) == 1, name
        inserted = {"loop": block, "replanner": block + "\n", "redo": block + "\n"}.get(name, "\n\n" + block)
        assert text.replace(inserted, "", 1) == base[name], name


def test_the_loop_prompt_stays_within_budget(tmp_path):
    """The pack adds its block and nothing else; with the largest index the format allows, the loop's system prompt
    stays below a fifth of `engineer_loop_compact_at_tokens` and one tool result's inline size barely moves."""
    from cmbagent_lg.self_debug.prompts import loop_engineer_instructions

    est = L.estimate_tokens
    from langchain_core.messages import HumanMessage

    # The largest pack of this shape that the index budget admits.
    for n in range(90, 0, -1):
        entries = {f"topic-{i:02d}": (f"Topic {i} of the archive", ["t"], f"when the work reaches topic {i} of it",
                                      "t\n") for i in range(n)}
        d = make_pack(tmp_path / f"p{n}", entries=entries)
        try:
            p = D.load_pack(d)
            break
        except D.DataPackError:
            continue
    lines = D.estimate_tokens(D.index_lines(p))
    assert 0.95 * D.INDEX_MAX_TOKENS < lines <= D.INDEX_MAX_TOKENS
    ctx0 = PlanContext(main_task="Count the rows", engineer_mode="loop")
    ctx1 = PlanContext(main_task="Count the rows", engineer_mode="loop", data_pack=str(d))
    t0 = est([HumanMessage(loop_engineer_instructions(ctx0, _step(), "", dict(TOOL_FACTS)))])
    t1 = est([HumanMessage(loop_engineer_instructions(ctx1, _step(), "", dict(TOOL_FACTS)))])
    # The loop counts 3 characters a token (conservative), the pack's budget 4: the block costs the loop at most
    # 4/3 of the index budget, plus its header, footer and how-to lines.
    assert 0 < t1 - t0 <= D.INDEX_MAX_TOKENS * 4 / 3 + 300
    assert t1 < ctx1.engineer_loop_compact_at_tokens / 5
    # What one tool result may keep inline shrinks with the prompt, by less than a tenth.
    assert L.inline_cap_bytes(ctx1, "x" * 3 * t1) >= 0.9 * L.inline_cap_bytes(ctx0, "x" * 3 * t0)


def test_the_test_packs_index_size(pack_dir):
    p = D.load_pack(pack_dir)
    print(f"index lines: {len(D.index_lines(p))} chars, ~{D.estimate_tokens(D.index_lines(p))} tokens; "
          f"loop block: {len(D.index_text(p))} chars, ~{D.estimate_tokens(D.index_text(p))} tokens")
    assert D.estimate_tokens(D.index_text(p)) < 400


# ── the loop's tools ──────────────────────────────────────────────────────


def box(tmp_path, pack=None, **kw):
    args = dict(shell_timeout=20, shell_timeout_max=30)
    args.update(kw)
    return L.Toolbox(tmp_path / "run", tmp_path / "run" / "logs" / "out", "codebase/step_1.py", pack=pack, **args)


def _notes():
    from cmbagent_lg.self_debug.prompts import LOOP_ENGINEER_YAML as Y

    return {k: Y[k] for k in ("budget_reached", "repeated_call")}


def test_without_a_pack_the_tools_and_the_shell_are_those_of_before(tmp_path):
    (tmp_path / "run").mkdir()
    b = box(tmp_path)
    assert [t.name for t in L.make_tools(b, L._Transcript(None), _notes())] == \
        ["shell", "read", "write", "edit", "grep", "glob"]
    assert b.pack_usage(["x.py"]) is None
    home = tmp_path / "home"
    assert L.loop_env(tmp_path, sys.executable, home, None) == L.loop_env(tmp_path, sys.executable, home, None, None)
    assert L.pack_env(None, None) is None and L.pack_env({"A": "1"}, None) == {"A": "1"}


def test_pack_tools_read_search_and_count(tmp_path, pack_dir):
    (tmp_path / "run").mkdir()
    p = D.load_pack(pack_dir)
    b = box(tmp_path, pack=p)
    tools = L.make_tools(b, L._Transcript(None), _notes())
    assert [t.name for t in tools] == ["shell", "read", "write", "edit", "grep", "glob", "pack_read", "pack_search"]
    by = {t.name: t for t in tools}
    assert set(by["pack_read"].args) == {"id"} and set(by["pack_search"].args) == {"query"}
    assert "grams" in by["pack_read"].invoke({"id": "units"})
    by["pack_read"].invoke({"id": "known-issues"})
    assert "Did you mean" in by["pack_read"].invoke({"id": "unit"})
    assert "missing-values" in by["pack_search"].invoke({"query": "sentinel"})
    use = b.pack_usage([])
    assert use["name"] == "sample-archive" and use["version"] == "1.2.0" and use["content_hash"] == p.content_hash
    assert use["reads"] == {"known-issues": 1, "units": 1} and use["searches"] == 1
    assert use["search_hits"]["missing-values"] == 1 and use["lib_imported"] is False


def test_the_library_is_first_on_the_shells_path_and_never_written(tmp_path, pack_dir):
    (tmp_path / "run").mkdir()
    p = D.load_pack(pack_dir)
    b = box(tmp_path, pack=p)
    out = b.shell("python -c 'import archhelp, sys; print(archhelp.PACK_MARK, archhelp.shard_of(\"f_07\"), "
                  "sys.path[1])'")
    assert "helpers-v1 7" in out and str(p.lib_dir) in out
    assert not list(p.lib_dir.rglob("__pycache__"))
    assert b.pack_usage([])["lib_imported_in"] == ["shell"]
    env = b._env()
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(p.lib_dir) and env["PYTHONDONTWRITEBYTECODE"] == "1"


class Scripted(BaseChatModel):
    replies: list

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        nxt = self.replies.pop(0)
        return ChatResult(generations=[ChatGeneration(message=nxt(messages) if callable(nxt) else nxt)])


def call(name, **args):
    call.n = getattr(call, "n", 0) + 1
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": f"d{call.n}", "type": "tool_call"}])


SCRIPT = ("import archhelp\n\nif __name__ == '__main__':\n"
          "    print('shard', archhelp.shard_of('rows_12'))\n")


def _run_loop(tmp_path, monkeypatch, replies, **kw):
    monkeypatch.setattr(L, "loop_model", lambda c, m: Scripted(replies=replies))
    c = PlanContext(main_task="t", engineer_mode="loop", engineer_loop_max_tool_calls=20, engineer_loop_max_wall_s=120,
                    **kw)
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    return L.run_loop(c, "SYSTEM", run, 1, 1), run


def test_the_loop_logs_pack_calls_and_records_their_use(tmp_path, monkeypatch, pack_dir):
    res, run = _run_loop(tmp_path, monkeypatch, [
        call("pack_search", query="shard file name"),
        call("pack_read", id="file-layout"),
        call("write", path="codebase/step_1.py", content=SCRIPT),
        call("shell", command="python codebase/step_1.py"),
        lambda msgs: AIMessage("done" if "shard 12" in str(msgs[-1].content) else "no output"),
    ], data_pack=str(pack_dir))
    assert res["final_text"] == "done" and res["final_run_ok"]
    use = res["data_pack"]
    assert use["reads"] == {"file-layout": 1} and use["searches"] == 1
    assert use["lib_imported"] and use["lib_imported_in"] == ["codebase/step_1.py"]
    lines = [json.loads(x) for x in (run / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()]
    tools = [r for r in lines if r["kind"] == "tool"]
    assert tools[0]["tool"] == "pack_search" and tools[0]["args"] == {"query": "shard file name"}
    assert "file-layout" in tools[0]["output"]
    assert tools[1]["tool"] == "pack_read" and "last two digits" in tools[1]["output"]
    assert lines[-1]["kind"] == "end" and lines[-1]["data_pack"]["reads"] == {"file-layout": 1}
    assert not list(Path(D.load_pack(pack_dir).lib_dir).rglob("__pycache__"))


def test_without_a_pack_the_loops_end_record_is_that_of_before(tmp_path, monkeypatch):
    res, run = _run_loop(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content="if __name__ == '__main__':\n    print(1)\n"),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("done"),
    ])
    assert "data_pack" not in res
    end = json.loads((run / "logs" / "step_1_loop_attempt_1.jsonl").read_text().splitlines()[-1])
    assert "data_pack" not in end


def test_loop_totals_sum_the_pack_use_only_with_a_pack():
    from cmbagent_lg.self_debug.nodes import _add_loop_totals

    plain = _add_loop_totals(None, {"model_calls": 2})
    assert not any(k.startswith("pack_") for k in plain)
    use = {"name": "sample-archive", "reads": {"units": 2}, "searches": 1, "lib_imported": False}
    t = _add_loop_totals(None, {"model_calls": 2, "data_pack": use})
    t = _add_loop_totals(t, {"model_calls": 1, "data_pack": {**use, "reads": {"units": 1, "file-layout": 1},
                                                              "lib_imported": True}})
    assert t["pack_reads"] == {"file-layout": 1, "units": 3} and t["pack_searches"] == 2 and t["pack_lib_imported"]
    assert t["loops"] == 2 and t["model_calls"] == 3


# ── the executor's environment ────────────────────────────────────────────


def test_the_executors_run_has_the_library_first_on_its_path(tmp_path, pack_dir):
    from cmbagent_lg.self_debug import nodes as sd

    work = tmp_path / "w"
    (work / "codebase").mkdir(parents=True)
    state = {"work_dir": str(work), "step_number": 1}
    lib = str(D.load_pack(pack_dir).lib_dir)
    one_shot = PlanContext(main_task="t")
    assert sd._run_policy(one_shot, state, 1, work / "codebase" / "step_1.py", work, work / "codebase")[1] is None
    env = sd._run_policy(PlanContext(main_task="t", data_pack=str(pack_dir)), state, 1,
                         work / "codebase" / "step_1.py", work, work / "codebase")[1]
    assert env["PYTHONPATH"].split(os.pathsep)[0] == lib and env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert {k: v for k, v in env.items() if k not in ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE")} == \
        {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE")}
    loop0 = sd._run_policy(PlanContext(main_task="t", engineer_mode="loop"), state, 1,
                           work / "codebase" / "step_1.py", work, work / "codebase")[1]
    loop1 = sd._run_policy(PlanContext(main_task="t", engineer_mode="loop", data_pack=str(pack_dir)), state, 1,
                           work / "codebase" / "step_1.py", work, work / "codebase")[1]
    assert "PYTHONDONTWRITEBYTECODE" not in loop0 or loop0.get("PYTHONDONTWRITEBYTECODE") == os.environ.get(
        "PYTHONDONTWRITEBYTECODE")
    assert loop1["PYTHONPATH"].split(os.pathsep)[0] == lib
    assert lib not in loop0.get("PYTHONPATH", "")


def test_the_loops_final_run_is_still_reusable_with_a_pack(tmp_path, monkeypatch, pack_dir):
    """The loop's shell and the executor give the script the same environment, so the loop's final run stands as
    the step's run (`final_run.reusable`) with a pack as without."""
    from cmbagent_lg.self_debug import final_run as FR
    from cmbagent_lg.self_debug import nodes as sd

    res, run = _run_loop(tmp_path, monkeypatch, [
        call("write", path="codebase/step_1.py", content=SCRIPT),
        call("shell", command="python codebase/step_1.py"),
        AIMessage("done"),
    ], data_pack=str(pack_dir))
    assert res["final_run_ok"]
    ctx = PlanContext(main_task="t", engineer_mode="loop", data_pack=str(pack_dir))
    logs = run / "logs"
    rec, digest = FR.load(logs, 1)
    env = FR.env_digest(L.loop_env(run, sys.executable, L.loop_home(logs, 1), L.package_path(ctx, run),
                                   D.lib_path(ctx)))
    assert rec["env_digest"] == env
    assert sd._run_policy(ctx, {"work_dir": str(run)}, 1, run / "codebase" / "step_1.py", run,
                          run / "codebase")[1] is not None


# ── run records ───────────────────────────────────────────────────────────


def _plan():
    return Plan(sub_tasks=[_step(), _step("researcher")])


def test_the_run_records_carry_the_pack_and_its_use(tmp_path, pack_dir):
    from cmbagent_lg.deep_research import nodes as dr

    ctx = PlanContext(main_task="t", data_pack=str(pack_dir))
    outcomes = [{"step_number": 1, "fulfilled": True,
                 "loop_totals": {"pack_reads": {"units": 2}, "pack_searches": 3, "pack_lib_imported": True}},
                {"step_number": 2, "fulfilled": True}]
    dr._checkpoint(str(tmp_path), _plan(), outcomes, ["a", "b"], ctx=ctx)
    p = D.load_pack(pack_dir)
    for name in ("analysis_status.json", "deep_research_run.json"):
        rec = json.loads((tmp_path / "logs" / name).read_text())["data_pack"]
        assert (rec["name"], rec["version"], rec["content_hash"]) == ("sample-archive", "1.2.0", p.content_hash)
        assert rec["reads"] == {"units": 2} and rec["searches"] == 3 and rec["lib_imported_steps"] == [1]


def test_without_a_pack_the_run_records_are_those_of_before(tmp_path):
    from cmbagent_lg.deep_research import nodes as dr

    outcomes = [{"step_number": 1, "fulfilled": True}]
    dr._checkpoint(str(tmp_path / "a"), _plan(), outcomes, ["a"], ctx=PlanContext(main_task="t"))
    dr._checkpoint(str(tmp_path / "b"), _plan(), outcomes, ["a"])
    for name in ("analysis_status.json", "deep_research_run.json"):
        a = json.loads((tmp_path / "a" / "logs" / name).read_text())
        b = json.loads((tmp_path / "b" / "logs" / name).read_text())
        a.pop("updated_at", None), b.pop("updated_at", None)
        assert a == b and "data_pack" not in a
    s = persistence.analysis_status(_plan(), outcomes)
    s.pop("updated_at")
    s2 = persistence.analysis_status(_plan(), outcomes, None)
    s2.pop("updated_at")
    assert s == s2


def test_a_pack_broken_after_the_start_is_recorded_not_fatal(tmp_path, pack_dir):
    from cmbagent_lg.deep_research import nodes as dr

    ctx = PlanContext(main_task="t", data_pack=str(pack_dir))
    (pack_dir / "pack.yaml").write_text("name: [\n")
    dr._checkpoint(str(tmp_path), _plan(), [], [], ctx=ctx)
    rec = json.loads((tmp_path / "logs" / "analysis_status.json").read_text())["data_pack"]
    assert "not valid YAML" in rec["error"]


# ── the researcher ────────────────────────────────────────────────────────


def test_the_tool_using_researcher_gets_the_pack_tools(pack_dir):
    from cmbagent_lg.researcher.react_researcher import _pack_tools

    seen = []
    assert _pack_tools(PlanContext(main_task="t"), seen, set()) == ([], "")
    tools, guidance = _pack_tools(PlanContext(main_task="t", data_pack=str(pack_dir)), seen, set())
    assert [t.__name__ for t in tools] == ["pack_read", "pack_search"] and "pack_read(id)" in guidance
    assert "grams" in tools[0](id="units") and "missing-values" in tools[1](query="sentinel")
    assert [s["tool"] for s in seen] == ["pack_read", "pack_search"]


def test_the_engineer_node_gives_the_loop_the_index(tmp_path, monkeypatch, pack_dir):
    from cmbagent_lg.self_debug import nodes

    seen = {}

    def fake_loop(c, system, work_dir, n, attempt, logs_dir=None, user_message="", step=None, **kw):
        seen["system"] = system
        (Path(work_dir) / "codebase" / f"step_{n}.py").write_text("print(1)\n")
        return {"final_text": "ok", "stop": "done", "script_path": f"codebase/step_{n}.py", "tool_calls": 1,
                "model_calls": 1, "wall_s": 1.0,
                "data_pack": {"name": "sample-archive", "reads": {"units": 1}, "searches": 0, "lib_imported": True}}

    monkeypatch.setattr(L, "run_loop", fake_loop)
    state = {"step": _step(), "step_number": 1, "work_dir": str(tmp_path), "attempts": 0}
    rt = SimpleNamespace(context=PlanContext(main_task="t", engineer_mode="loop", data_pack=str(pack_dir)))
    fn = nodes.engineer.__wrapped__ if hasattr(nodes.engineer, "__wrapped__") else nodes.engineer
    out = fn(state, rt)
    assert D.index_text(D.load_pack(pack_dir), "tools") in seen["system"]
    assert out["loop_totals"]["pack_reads"] == {"units": 1} and out["loop_totals"]["pack_lib_imported"]


class _Researcher:
    """A model that reads one pack entry, then writes the report."""

    def __init__(self, log):
        self.log, self.n = log, 0

    def bind_tools(self, tools):
        self.log["bound"] = [getattr(t, "__name__", "?") for t in tools]
        return self

    def invoke(self, messages, config=None):
        self.n += 1
        self.log.setdefault("systems", []).append(messages[0].content)
        if self.n == 1:
            return AIMessage(content="", tool_calls=[{"name": "pack_read", "args": {"id": "units"}, "id": "r1"}])
        return AIMessage(content="# Report\nThe weights are in grams (entry `units`).")


def test_the_researcher_reads_the_pack_and_logs_it(tmp_path, monkeypatch, pack_dir):
    from cmbagent_lg.researcher import react_researcher as RR

    work = tmp_path / "work"
    for d in ("data", "reports", "logs"):
        (work / d).mkdir(parents=True)
    log = {}
    monkeypatch.setattr(RR, "_proposer", lambda ctx: _Researcher(log))
    ctx = PlanContext(main_task="t", vlm_enabled=False, data_pack=str(pack_dir))
    state = {"step": _step("researcher"), "work_dir": str(work), "step_number": 1, "attempts": 0}
    out = RR.react_researcher(state, SimpleNamespace(context=ctx))
    assert {"pack_read", "pack_search", "list_workspace"} <= set(log["bound"])
    system = log["systems"][0]
    assert D.index_text(D.load_pack(pack_dir), "tools") in system and "Data pack tools (READ-ONLY)" in system
    assert "grams" in out["current_report"]
    rec = json.loads((work / "logs" / "step_1_researcher_tools.json").read_text())
    assert rec["sources_read"][0]["tool"] == "pack_read" and "grams, not kilograms" in rec["sources_read"][0]["output"]


def test_without_a_pack_the_researcher_binds_the_tools_of_before(tmp_path, monkeypatch):
    from cmbagent_lg.researcher import react_researcher as RR

    work = tmp_path / "work"
    for d in ("data", "reports", "logs"):
        (work / d).mkdir(parents=True)
    log = {}

    class _Plain(_Researcher):
        def invoke(self, messages, config=None):
            self.log.setdefault("systems", []).append(messages[0].content)
            return AIMessage(content="# Report\nNothing to read.")

    monkeypatch.setattr(RR, "_proposer", lambda ctx: _Plain(log))
    ctx = PlanContext(main_task="t", vlm_enabled=False)
    RR.react_researcher({"step": _step("researcher"), "work_dir": str(work), "step_number": 1, "attempts": 0},
                        SimpleNamespace(context=ctx))
    assert log["bound"] == ["list_workspace", "read_file"]
    assert "pack" not in log["systems"][0].lower().replace("package", "")
