"""Data packs, format v1: a versioned directory of knowledge about one dataset, read through one generic mechanism.

    <pack>/
      pack.yaml              the manifest: name, version, description, data_root, entries, lib, known_issues
      references/*.md        one topic per file (the entries)
      lib/<module>/          helper code the agents' scripts import (read-only), optional
      known_issues.md        problems seen in runs, optional
      CHANGELOG.md

`load_pack` reads and validates a pack and raises `DataPackError` listing every problem; `pack_of(ctx)` is the
validated pack of a run (`PlanContext.data_pack`), cached per pack directory and its files' sizes and times. The
agents see `index_text` (each entry's id, title and when to read it, and the library's summary: never the
entries); the loop's tools `pack_read` and `pack_search` are `read_entry` and `search_text`; the run's records carry
`record` (name, version, content hash). Nothing here names a dataset: a pack's content is the caller's.
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import math
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

FORMAT_VERSION = 1
MANIFEST = "pack.yaml"
# An entry is a short topic (aim under 1,500 words): one file larger than this is refused.
MAX_ENTRY_BYTES = 20_000
# The index (id, title and when of every entry, and the library's summary) in the agents' system prompts, in
# estimated tokens (`estimate_tokens`).
INDEX_MAX_TOKENS = 1500
# Characters one `pack_read` returns (an entry fits whole; the known issues may grow longer).
READ_MAX_CHARS = 24_000
# `pack_search`: entries returned, and characters of each snippet.
SEARCH_MAX_RESULTS = 5
SNIPPET_CHARS = 240
# A pack holds knowledge and helper code, not data: a pack directory beyond these is refused.
MAX_PACK_FILES = 5_000
MAX_PACK_BYTES = 50 * 1024 * 1024
# The id under which `pack_read` returns the pack's known issues, when it declares them.
KNOWN_ISSUES_ID = "known-issues"

_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_MODULE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_TOP_KEYS = {"name", "version", "description", "data_root", "entries", "lib", "known_issues"}
_REQUIRED_TOP = ("name", "version", "description", "entries")
_ENTRY_KEYS = {"id", "title", "file", "tags", "when"}
_LIB_KEYS = {"path", "import", "summary"}
_HASH_SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
_HASH_SKIP_SUFFIXES = (".pyc", ".pyo")
_STOP = {"a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from", "how", "i", "in", "is", "it", "of",
         "on", "or", "the", "to", "what", "when", "which", "with"}


class DataPackError(ValueError):
    """A data pack that cannot be used: the message names the pack and every problem found."""


@dataclass(frozen=True)
class Entry:
    id: str
    title: str
    file: str                 # relative to the pack directory, as the manifest gives it
    path: Path                # absolute
    tags: tuple = ()
    when: str = ""

    def text(self) -> str:
        return self.path.read_text(encoding="utf-8", errors="replace")


@dataclass(frozen=True)
class DataPack:
    root: Path
    name: str
    version: str
    description: str
    entries: tuple
    content_hash: str
    data_root: Optional[str] = None
    lib_dir: Optional[Path] = None       # absolute: what goes first on the module search path
    lib_import: Optional[str] = None
    lib_summary: str = ""
    known_issues: Optional[Path] = None
    _by_id: dict = field(default_factory=dict, repr=False, compare=False)

    def entry(self, entry_id: str) -> Optional[Entry]:
        return self._by_id.get(entry_id)

    @property
    def ids(self) -> list:
        return [e.id for e in self.entries]


# ── loading and validation ────────────────────────────────────────────────


def _one_line(v) -> bool:
    return isinstance(v, str) and bool(v.strip()) and "\n" not in v.strip()


def _inside(root: Path, rel: str) -> Optional[Path]:
    """`rel` resolved under `root`, or None when it is absolute or leaves the pack directory."""
    if not isinstance(rel, str) or not rel.strip() or os.path.isabs(rel):
        return None
    p = (root / rel).resolve()
    try:
        p.relative_to(root)
    except ValueError:
        return None
    return p


def _pack_files(root: Path) -> list:
    """(relative posix path, absolute path) of every file of the pack, sorted; caches and compiled files left out."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _HASH_SKIP_DIRS)
        for f in sorted(filenames):
            if f.endswith(_HASH_SKIP_SUFFIXES) or f == ".DS_Store":
                continue
            p = Path(dirpath) / f
            out.append((p.relative_to(root).as_posix(), p))
            if len(out) > MAX_PACK_FILES:
                return out
    return out


def content_hash(root) -> str:
    """sha256 over every file of the pack (its relative path and its bytes, in path order), caches excluded: two
    copies of the same pack version have the same hash wherever they are."""
    root = Path(root).expanduser().resolve()
    h = hashlib.sha256()
    for rel, p in _pack_files(root):
        h.update(rel.encode("utf-8") + b"\0")
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


def estimate_tokens(text: str) -> int:
    """Tokens of `text`, estimated at four characters a token."""
    return math.ceil(len(text or "") / 4)


@functools.lru_cache(maxsize=1)
def prompt_texts() -> dict:
    """The parsed `templates/datapack.yaml`: the prompt text of the pack's block."""
    from cmbagent_lg.prompt_utils import load_yaml

    return load_yaml("cmbagent_lg.datapack.templates", "datapack.yaml")


def load_pack(path) -> DataPack:
    """Read and validate the pack at `path` (its directory, or its `pack.yaml`). Raises `DataPackError` naming every
    problem: a manifest that is missing or not a mapping, a key the format does not have, a name, version or id of
    the wrong form, a duplicate id, a `when` or title that is not one line, an entry file that is missing, outside
    the pack or larger than `MAX_ENTRY_BYTES`, a library whose directory or module is missing, a known-issues file
    that is missing, a pack directory too large to be knowledge, or an index over `INDEX_MAX_TOKENS`."""
    if path is None or not str(path).strip():
        raise DataPackError("data pack: no path given")
    root = Path(os.path.expandvars(os.path.expanduser(str(path))))
    if root.name == MANIFEST and root.is_file():
        root = root.parent
    root = root.resolve()
    where = f"data pack {root}"
    if not root.is_dir():
        raise DataPackError(f"{where}: not a directory")
    manifest = root / MANIFEST
    if not manifest.is_file():
        raise DataPackError(f"{where}: no {MANIFEST}")
    try:
        doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise DataPackError(f"{where}: {MANIFEST} is not valid YAML: {' '.join(str(e).split())}") from None
    if not isinstance(doc, dict):
        raise DataPackError(f"{where}: {MANIFEST} must be a mapping (name, version, description, entries, ...)")

    problems: list = []
    unknown = sorted(str(k) for k in doc if k not in _TOP_KEYS)
    if unknown:
        problems.append(f"unknown key(s) {', '.join(unknown)} (format v{FORMAT_VERSION} has "
                        f"{', '.join(sorted(_TOP_KEYS))})")
    for k in _REQUIRED_TOP:
        if k not in doc:
            problems.append(f"missing key '{k}'")
    name, version, description = doc.get("name"), doc.get("version"), doc.get("description")
    if "name" in doc and not (isinstance(name, str) and _ID.match(name)):
        problems.append(f"name {name!r} must be a lowercase-hyphen id (letters, digits and single hyphens)")
    if "version" in doc and not (isinstance(version, str) and _SEMVER.match(version)):
        problems.append(f"version {version!r} must be a semantic version such as 1.0.0 (quote it in YAML)")
    if "description" in doc and not _one_line(description):
        problems.append("description must be one non-empty line")
    data_root = doc.get("data_root")
    if data_root is not None and not isinstance(data_root, str):
        problems.append("data_root must be a path (a string)")

    entries: list = []
    raw = doc.get("entries")
    if "entries" in doc and not (isinstance(raw, list) and raw):
        problems.append("entries must be a non-empty list")
        raw = []
    seen: set = set()
    for i, e in enumerate(raw or []):
        label = f"entry {i + 1}"
        if not isinstance(e, dict):
            problems.append(f"{label} must be a mapping (id, title, file, tags, when)")
            continue
        eid = e.get("id")
        if isinstance(eid, str):
            label = f"entry '{eid}'"
        bad = sorted(str(k) for k in e if k not in _ENTRY_KEYS)
        if bad:
            problems.append(f"{label}: unknown key(s) {', '.join(bad)}")
        for k in ("id", "title", "file", "when"):
            if k not in e:
                problems.append(f"{label}: missing '{k}'")
        if "id" in e:
            if not (isinstance(eid, str) and _ID.match(eid)):
                problems.append(f"{label}: id {eid!r} must be a lowercase-hyphen id")
            elif eid in seen:
                problems.append(f"{label}: duplicate id")
            seen.add(eid)
        for k in ("title", "when"):
            if k in e and not _one_line(e[k]):
                problems.append(f"{label}: {k} must be one non-empty line")
        tags = e.get("tags", [])
        if tags is None:
            tags = []
        if not (isinstance(tags, list) and all(_one_line(t) for t in tags)):
            problems.append(f"{label}: tags must be a list of words")
            tags = []
        p = None
        if "file" in e:
            p = _inside(root, e["file"])
            if p is None:
                problems.append(f"{label}: file {e['file']!r} must be a relative path inside the pack")
            elif not p.is_file():
                problems.append(f"{label}: file {e['file']} does not exist")
                p = None
            elif p.stat().st_size > MAX_ENTRY_BYTES:
                problems.append(f"{label}: file {e['file']} is {p.stat().st_size} bytes, more than "
                                f"{MAX_ENTRY_BYTES} (split the topic)")
                p = None
        if p is not None and isinstance(eid, str) and _ID.match(eid) and _one_line(e.get("title")) \
                and _one_line(e.get("when")):
            entries.append(Entry(id=eid, title=" ".join(e["title"].split()), file=e["file"], path=p,
                                 tags=tuple(" ".join(t.split()) for t in tags), when=" ".join(e["when"].split())))

    lib_dir = lib_import = None
    lib_summary = ""
    lib = doc.get("lib")
    if lib is not None:
        if not isinstance(lib, dict):
            problems.append("lib must be a mapping (path, import, summary)")
        else:
            bad = sorted(str(k) for k in lib if k not in _LIB_KEYS)
            if bad:
                problems.append(f"lib: unknown key(s) {', '.join(bad)}")
            for k in ("path", "import", "summary"):
                if k not in lib:
                    problems.append(f"lib: missing '{k}'")
            d = _inside(root, lib.get("path")) if "path" in lib else None
            if "path" in lib and (d is None or not d.is_dir()):
                problems.append(f"lib: path {lib.get('path')!r} must be a directory inside the pack")
                d = None
            mod = lib.get("import")
            if "import" in lib and not (isinstance(mod, str) and _MODULE.match(mod)):
                problems.append(f"lib: import {mod!r} must be a module name")
                mod = None
            if d is not None and isinstance(mod, str):
                top = mod.split(".")[0]
                if not ((d / top / "__init__.py").is_file() or (d / f"{top}.py").is_file()):
                    problems.append(f"lib: module {top} is not in {lib.get('path')} (no {top}/__init__.py or {top}.py)")
            summary = lib.get("summary")
            if "summary" in lib and not (isinstance(summary, str) and summary.strip()):
                problems.append("lib: summary must be text (one line per public function, or an entry id)")
            if d is not None and isinstance(mod, str) and isinstance(summary, str) and summary.strip():
                lib_dir, lib_import, lib_summary = d, mod, summary.strip()

    known = None
    ki = doc.get("known_issues")
    if ki is not None:
        known = _inside(root, ki) if isinstance(ki, str) else None
        if known is None or not known.is_file():
            problems.append(f"known_issues {ki!r} must name a file inside the pack")
            known = None
        elif KNOWN_ISSUES_ID in seen:
            problems.append(f"entry id '{KNOWN_ISSUES_ID}' is reserved for the known issues")

    files = _pack_files(root)
    if len(files) > MAX_PACK_FILES:
        problems.append(f"the pack directory has more than {MAX_PACK_FILES} files: a pack holds knowledge and "
                        "helper code, not data")
    else:
        total = sum(p.stat().st_size for _, p in files)
        if total > MAX_PACK_BYTES:
            problems.append(f"the pack directory holds {total} bytes, more than {MAX_PACK_BYTES}: a pack holds "
                            "knowledge and helper code, not data")

    if not problems:
        pack = DataPack(root=root, name=name, version=version, description=" ".join(description.split()),
                        entries=tuple(entries), content_hash=content_hash(root), data_root=data_root,
                        lib_dir=lib_dir, lib_import=lib_import, lib_summary=lib_summary, known_issues=known,
                        _by_id={e.id: e for e in entries})
        n = estimate_tokens(index_lines(pack))
        if n > INDEX_MAX_TOKENS:
            problems.append(f"the index (id, title and when of every entry, and the lib summary) is about {n} "
                            f"tokens, more than {INDEX_MAX_TOKENS}: shorten titles and 'when' lines, or merge "
                            "entries")
        else:
            return pack
    raise DataPackError(f"{where} is malformed ({len(problems)} problem{'s' if len(problems) > 1 else ''}):\n"
                        + "\n".join(f"  - {p}" for p in problems))


_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def _signature(root: Path) -> tuple:
    out = []
    for rel, p in _pack_files(root):
        try:
            st = p.stat()
            out.append((rel, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append((rel, -1, -1))
    return tuple(out)


def cached_pack(path) -> DataPack:
    """`load_pack(path)`, kept while no file of the pack changes size or time. Raises as `load_pack`."""
    root = Path(os.path.expandvars(os.path.expanduser(str(path))))
    if root.name == MANIFEST and root.is_file():
        root = root.parent
    root = root.resolve()
    sig = _signature(root) if root.is_dir() else None
    with _CACHE_LOCK:
        hit = _CACHE.get(str(root))
    if hit is not None and sig is not None and hit[0] == sig:
        return hit[1]
    pack = load_pack(root)
    with _CACHE_LOCK:
        _CACHE[str(root)] = (sig, pack)
    return pack


def pack_of(ctx) -> Optional[DataPack]:
    """The run's data pack (`ctx.data_pack`), validated, or None when the run names none. Raises `DataPackError`."""
    path = getattr(ctx, "data_pack", None)
    if path is None or (isinstance(path, str) and not path.strip()):
        return None
    return cached_pack(path)


def lib_path(ctx) -> Optional[Path]:
    """The directory the run's pack puts first on the module search path, or None."""
    pack = pack_of(ctx)
    return pack.lib_dir if pack is not None else None


def record(pack: Optional[DataPack]) -> Optional[dict]:
    """What a run's records carry about its pack: name, version, content hash and directory."""
    if pack is None:
        return None
    return {"name": pack.name, "version": pack.version, "content_hash": pack.content_hash, "path": str(pack.root),
            "lib_import": pack.lib_import}


def run_record(ctx, outcomes=()) -> Optional[dict]:
    """The run's records' `data_pack` (`analysis_status.json`, `deep_research_run.json`): `record` of the run's pack,
    and its use summed over the steps' outcomes so far (each step's `loop_totals`): the reads per entry, the
    searches, and the steps whose loops imported the library. None when the run names no pack."""
    pack = pack_of(ctx)
    if pack is None:
        return None
    reads: dict = {}
    searches = 0
    lib_steps = []
    for i, o in enumerate(outcomes or []):
        t = o.get("loop_totals") if isinstance(o, dict) else None
        if not isinstance(t, dict):
            continue
        for k, v in (t.get("pack_reads") or {}).items():
            reads[k] = reads.get(k, 0) + int(v or 0)
        searches += int(t.get("pack_searches") or 0)
        if t.get("pack_lib_imported"):
            lib_steps.append(o.get("step_number", i + 1))
    return {**record(pack), "reads": dict(sorted(reads.items())), "searches": searches,
            "lib_imported_steps": lib_steps}


# ── the index ─────────────────────────────────────────────────────────────


def index_lines(pack: DataPack) -> str:
    """The part of the index the pack itself supplies, which `INDEX_MAX_TOKENS` bounds: one line per entry (id,
    title, when), the known-issues line, and the library's line."""
    y = prompt_texts()
    lines = [y["entry_line"].format(id=e.id, title=e.title, when=e.when) for e in pack.entries]
    if pack.known_issues is not None:
        lines.append(y["known_issues_line"].format(id=KNOWN_ISSUES_ID))
    if pack.lib_import:
        summary = pack.lib_summary
        if pack.entry(summary.strip()) is not None:
            summary = y["lib_summary_ref"].format(id=summary.strip())
        lines.append(" ".join(y["lib"].format(module=pack.lib_import, summary="").split()))
        lines.append(summary)
    return "\n".join(lines)


def index_text(pack: DataPack, how: str = "tools") -> str:
    """The block the agents' system prompts carry: a header with the pack's name, version and description, the
    index (`index_lines`), and how this agent reaches the entries (`how`: "tools" for the loop engineer and the
    tool-using researcher, "planner", or "none")."""
    y = prompt_texts()
    head = y["header"].format(name=pack.name, version=pack.version, description=pack.description,
                              lib_clause=y["lib_clause"] if pack.lib_import else "").rstrip()
    how_text = {"tools": y["how_tools"], "planner": y["how_planner"], "none": y["how_no_tools"]}[how]
    return "\n".join([head, index_lines(pack), " ".join(how_text.split()), y["footer"]]) + "\n"


def prompt_block(ctx, how: str = "tools") -> str:
    """`index_text` of the run's pack, or "" when the run names none (the prompts are then those of before)."""
    pack = pack_of(ctx)
    return index_text(pack, how) if pack is not None else ""


# ── reading and searching ─────────────────────────────────────────────────


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} more characters not shown: the entry is cut at {limit} ...]"


def read_entry(pack: DataPack, entry_id: str, max_chars: int = READ_MAX_CHARS) -> tuple:
    """(text, id read or None) for `pack_read`: the entry's title and text, capped at `max_chars`; for an unknown
    id, an error naming the closest ids and (text, None)."""
    key = " ".join(str(entry_id or "").split()).strip("`'\" ").lower()
    if key == KNOWN_ISSUES_ID and pack.known_issues is not None:
        text = pack.known_issues.read_text(encoding="utf-8", errors="replace")
        return _cap(f"# Known issues (`{KNOWN_ISSUES_ID}`, data pack {pack.name} {pack.version})\n\n{text}",
                    max_chars), KNOWN_ISSUES_ID
    e = pack.entry(key)
    if e is None:
        ids = pack.ids + ([KNOWN_ISSUES_ID] if pack.known_issues is not None else [])
        close = difflib.get_close_matches(key, ids, n=3, cutoff=0.5)
        hint = f" Did you mean {', '.join(close)}?" if close else ""
        return (f"Error: the data pack has no entry {entry_id!r}.{hint} Its ids: {', '.join(ids)}. "
                "`pack_search(query)` finds entries by keyword."), None
    return _cap(f"# {e.title} (`{e.id}`, data pack {pack.name} {pack.version})\n\n{e.text()}", max_chars), e.id


def _words(text: str) -> list:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _terms(query: str) -> list:
    out = []
    for w in _words(query):
        if w not in _STOP and w not in out:
            out.append(w)
    return out


def _match(term: str, word: str) -> bool:
    if term == word:
        return True
    return min(len(term), len(word)) >= 4 and (word.startswith(term) or term.startswith(word))


def search(pack: DataPack, query: str, k: int = SEARCH_MAX_RESULTS) -> list:
    """The entries that best match `query`, best first: [{"id", "title", "score", "snippet"}]. Keyword scoring,
    deterministic: each query word found in the id or title counts 4, in the tags 4, in `when` 2, in the text once
    per occurrence up to 5; the whole query found as a phrase in the text adds 3. A word matches a word equal to it,
    or (both of four letters or more) one it begins or that begins it. Ties keep the manifest's order."""
    terms = _terms(query)
    if not terms:
        return []
    phrase = " ".join(_words(query))
    scored = []
    for order, e in enumerate(pack.entries):
        text = e.text()
        head = _words(e.id.replace("-", " ") + " " + e.title)
        tags = _words(" ".join(e.tags))
        when = _words(e.when)
        body = _words(text)
        score = 0
        for t in terms:
            score += 4 * any(_match(t, w) for w in head)
            score += 4 * any(_match(t, w) for w in tags)
            score += 2 * any(_match(t, w) for w in when)
            score += min(5, sum(1 for w in body if _match(t, w)))
        if len(terms) > 1 and phrase and phrase in " ".join(body):
            score += 3
        if score > 0:
            scored.append((-score, order, e, text))
    scored.sort(key=lambda s: (s[0], s[1]))
    out = []
    for neg, _, e, text in scored[:max(1, int(k))]:
        out.append({"id": e.id, "title": e.title, "score": -neg, "snippet": _snippet(text, terms) or e.when})
    return out


def _snippet(text: str, terms: list) -> str:
    """The line of `text` with the most distinct query words (the first such line), cut to `SNIPPET_CHARS`."""
    best, best_n = "", 0
    for line in text.splitlines():
        s = " ".join(line.split())
        if not s:
            continue
        ws = _words(s)
        n = sum(1 for t in terms if any(_match(t, w) for w in ws))
        if n > best_n:
            best, best_n = s, n
    if len(best) > SNIPPET_CHARS:
        best = best[:SNIPPET_CHARS - 3].rstrip() + "..."
    return best


def search_text(pack: DataPack, query: str, k: int = SEARCH_MAX_RESULTS) -> tuple:
    """(text, ids found) for `pack_search`."""
    hits = search(pack, query, k)
    if not hits:
        return (f"No entry of the data pack matches {query!r}. Its ids: {', '.join(pack.ids)}. Read one with "
                "`pack_read(id)`."), []
    lines = [f"{len(hits)} entr{'y' if len(hits) == 1 else 'ies'} of the data pack match {query!r} (best first); "
             "read one with `pack_read(id)`:"]
    for h in hits:
        lines.append(f"- `{h['id']}`: {h['title']}\n  {h['snippet']}")
    return "\n".join(lines), [h["id"] for h in hits]


# ── was the library imported ──────────────────────────────────────────────


def imports_module(text: str, module: Optional[str]) -> bool:
    """Whether `text` (a command line or Python source) imports `module` or a submodule of it: `import m`,
    `import x, m`, `import m.sub`, `from m import ...`, `from m.sub import ...`, `python -m m`, or
    `import_module("m")`. A static reading: it does not run anything."""
    if not text or not module:
        return False
    m = re.escape(module)
    pattern = (rf"(?:(?:^|[\s;:\"'(])(?:import\s+(?:[\w.]+\s*(?:as\s+\w+\s*)?,\s*)*{m}(?![\w])"
               rf"|from\s+{m}(?:\.[\w.]+)?\s+import\b"
               rf"|-m\s+{m}(?![\w]))"
               rf"|(?<![\w])import_module\(\s*[\"']{m}(?:\.[\w.]+)?[\"'])")
    return re.search(pattern, text, re.M) is not None
