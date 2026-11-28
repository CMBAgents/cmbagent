"""Values a script computes and reports but never applies: a static read, no model.

The step evaluator reads the script and its stdout. A script can state the formula it
implements (in a comment, a printed line, a saved metadata entry), compute one of the
formula's factors, print it and save it, and still never multiply the result by it: the
run is clean, the text is right and the numbers are wrong by that factor. Seen once on a
benchmark run, where every step verdict was "fulfilled" and the outputs were ten orders
of magnitude too large.

`find_unapplied(code)` parses the script with `ast` and follows where each named numeric
constant goes. It reports the arithmetic expressions that are only printed, formatted
into text or stored under a key nothing reads back, and whose named constants enter no
other computation of the script:

    RATE = 2.5e-3
    SPAN = 40.0
    meta = {"scale": RATE * SPAN ** 2}      # saved, and printed below
    total = sum(values)                     # the result: RATE and SPAN are not in it
    print("scale = %g" % (RATE * SPAN ** 2), "total =", total)

gives one finding, `scale = RATE * SPAN ** 2`, with the lines and the two names.
`render_facts(findings)` turns the findings into the lines of the evaluator's FACTS FROM
A STATIC READ OF THE SCRIPT section (`prompts.render_script_facts`). The findings are
facts for the evaluator to weigh against the formula the script states. No attempt is
refused or sent back because of them.

What counts, and what is left out so that the list stays short:

  * only names bound ONCE to a numeric constant or to arithmetic on such names (module
    constants, attribute constants of an imported module, pure calls on those). A value
    derived from data, a loop counter, an accumulator, a timing difference, a path or
    any other string is never a candidate: a statistic that is computed and printed is a
    result, not an unapplied factor;
  * a use in a comparison, an `assert`, a condition, an index, a call to any function
    that is not a print, a log, a formatter or a writer, a container handed to such a
    call, arithmetic with anything that is not such a constant (`RATE * table.sum()`,
    even inside a print), or the definition of a value that is itself used, is a use in
    a computation: the name is then not reported;
  * a dictionary entry is "stored under a key nothing reads back" only when the key is a
    string constant that the script uses nowhere else, and the dictionary is not passed
    to a function, unpacked or iterated;
  * an expression needs arithmetic to be reported (a constant printed as it is states
    nothing about a computation), and integer arithmetic on integer constants is left out
    (a count of expected items);
  * an expression whose named constants are all used in a computation elsewhere is left
    out, even when the name it is assigned to is only printed: it restates for a print or
    a record something the script computes with (`ratio = RATE / UNIT` beside a result
    that already contains `RATE / UNIT`). At least one of its constants must enter no
    other computation;
  * a name that only reaches a log call or an error message is ignored;
  * a name that also occurs in source text the script holds in a string (a module it
    writes and imports) is ignored: it may be used there.

Bounded: at most `MAX_FINDINGS` findings, each with at most `MAX_LINES` line numbers,
`MAX_NAMES` names and `MAX_EXPR` characters of expression. Never raises: a script that
does not parse, or anything unexpected, gives no finding.
"""

from __future__ import annotations

import ast
import re
from typing import List, Optional

MAX_FINDINGS = 5
MAX_LINES = 5
MAX_NAMES = 6
MAX_EXPR = 90

_PRINT_NAMES = {"print", "pprint", "display"}
_WRITE_ATTRS = {"write", "writelines", "print", "pprint", "writerow", "writerows"}
_LOG_ROOTS = {"logging", "logger", "log", "warnings"}
_LOG_ATTRS = {"debug", "info", "warning", "warn", "error", "critical", "exception", "log"}
# Calls that return their argument's value in another type: the context is the caller's.
_TRANSPARENT_NAMES = {"float", "int", "round", "str", "repr", "format"}
_TRANSPARENT_ATTRS = {"float64", "float32", "item", "tolist"}
_DUMP_PREFIXES = ("save", "dump", "write", "store")
_DUMP_NAMES = {"to_csv", "to_json", "to_pickle", "to_parquet", "to_hdf", "create_dataset",
               "safe_dump"}
_STORE_ATTRS = {"update", "setdefault", "append", "extend"}
_ITER_ATTRS = {"items", "values", "keys"}
_PURE_BUILTINS = {"float", "int", "abs", "pow", "round", "min", "max"}
_ARITH = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Pow, ast.Mod)

_EMBEDDED_SOURCE = re.compile(r"^\s*(?:def |import |from \w[\w.]* import )", re.M)
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")

_COMPUTE, _DEF = "compute", "def"
_PRINTED, _SAVED, _TEXT, _LOGGED = "printed", "saved", "text", "logged"


class _Scope:
    __slots__ = ("node", "parent", "is_class", "bound", "globals")

    def __init__(self, node, parent):
        self.node, self.parent = node, parent
        self.is_class = isinstance(node, ast.ClassDef)
        self.bound: dict = {}       # name -> list of (kind, statement or None)
        self.globals: set = set()


def _is_str(node) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str))


def _call_names(call: ast.Call):
    """`(root, last)` of the called name: `np.linalg.norm(x)` -> ("np", "norm");
    `print(x)` -> ("print", "print"); anything else -> (None, last or None)."""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id, f.id
    if isinstance(f, ast.Attribute):
        last, v = f.attr, f.value
        while isinstance(v, ast.Attribute):
            v = v.value
        return (v.id if isinstance(v, ast.Name) else None), last
    return None, None


def _is_print(call) -> bool:
    root, last = _call_names(call)
    if isinstance(call.func, ast.Name):
        return last in _PRINT_NAMES
    return last in _WRITE_ATTRS


def _is_log(call) -> bool:
    root, last = _call_names(call)
    return (isinstance(call.func, ast.Attribute) and last in _LOG_ATTRS
            and (root or "").lower() in _LOG_ROOTS)


def _is_dump(call) -> bool:
    _root, last = _call_names(call)
    return bool(last) and (last in _DUMP_NAMES or last.lower().startswith(_DUMP_PREFIXES))


def _is_transparent(call) -> bool:
    _root, last = _call_names(call)
    if isinstance(call.func, ast.Name):
        return last in _TRANSPARENT_NAMES
    return last in _TRANSPARENT_ATTRS


class _Reader:
    def __init__(self, tree):
        self.tree = tree
        self.module = _Scope(tree, None)
        self.imports: set = set()
        self.uses: dict = {}            # (scope, name) -> [Name node, ...]
        self.read_strings: set = set()
        self.embedded_names: set = set()    # identifiers of source text held in a string
        self._const_memo: dict = {}
        self._bind(tree, self.module, None)
        self._collect_uses()
        self._collect_strings()

    # ── scopes and bindings ──────────────────────────────────────────────

    def _add(self, scope, name, kind, stmt):
        if name in scope.globals:
            scope = self.module
        scope.bound.setdefault(name, []).append((kind, stmt))

    def _bind(self, node, scope, parent):
        node._parent, node._scope = parent, scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self._add(scope, node.name, "def", None)
            inner = _Scope(node, scope)
        elif isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp,
                               ast.GeneratorExp)):
            inner = _Scope(node, scope)
        else:
            inner = scope
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            scope.globals.update(node.names)
        elif isinstance(node, ast.arg):
            self._add(scope, node.arg, "arg", None)
        elif isinstance(node, ast.alias):
            name = (node.asname or node.name).split(".")[0]
            self._add(scope, name, "import", None)
            if isinstance(parent, ast.Import) and scope is self.module:
                self.imports.add(name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            self._add(scope, node.name, "other", None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            stmt = parent
            while isinstance(stmt, (ast.Tuple, ast.List, ast.Starred)):
                stmt = stmt._parent
            simple = isinstance(stmt, (ast.Assign, ast.AnnAssign)) and isinstance(node.ctx, ast.Store)
            self._add(scope, node.id, "assign" if simple else "other", stmt if simple else None)
        for child in ast.iter_child_nodes(node):
            self._bind(child, inner, node)

    def _resolve(self, node: ast.Name):
        scope, first = node._scope, True
        while scope is not None:
            if node.id in scope.bound and (first or not scope.is_class):
                return (scope, node.id)
            scope, first = scope.parent, False
        return None

    def _collect_uses(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                b = self._resolve(node)
                if b is not None:
                    self.uses.setdefault(b, []).append(node)

    def _collect_strings(self):
        """String constants in a position that can read a key back: everywhere but a
        dictionary display's key and the index of a subscript being assigned."""
        for node in ast.walk(self.tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            p = node._parent
            if isinstance(p, ast.Dict) and any(k is node for k in p.keys):
                continue
            if isinstance(p, ast.Subscript) and p.slice is node and isinstance(p.ctx, ast.Store):
                continue
            self.read_strings.add(node.value)
            # A script can write another module from a string and import it: the names
            # in that text are used there, out of this parse's sight.
            if node.value.count("\n") >= 2 and _EMBEDDED_SOURCE.search(node.value):
                self.embedded_names.update(_IDENTIFIER.findall(node.value))

    # ── numeric constants ────────────────────────────────────────────────

    def _definition(self, binding):
        """The expression a once-bound name is assigned, or None."""
        scope, name = binding
        sites = scope.bound.get(name) or []
        if len(sites) != 1 or sites[0][0] != "assign":
            return None
        stmt = sites[0][1]
        if isinstance(stmt, ast.AnnAssign):
            return stmt.value if isinstance(stmt.target, ast.Name) else None
        if len(stmt.targets) != 1:
            return None
        target = stmt.targets[0]
        if isinstance(target, ast.Name):
            return stmt.value
        if (isinstance(target, ast.Tuple) and isinstance(stmt.value, ast.Tuple)
                and len(target.elts) == len(stmt.value.elts)):
            for t, v in zip(target.elts, stmt.value.elts):
                if isinstance(t, ast.Name) and t.id == name:
                    return v
        return None

    def _const(self, expr, depth=0):
        """`(is a numeric constant expression, is not integer-only)`."""
        no = (False, False)
        if expr is None or depth > 30:
            return no
        if isinstance(expr, ast.Constant):
            v = expr.value
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return no
            return True, isinstance(v, float)
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.USub, ast.UAdd)):
            return self._const(expr.operand, depth + 1)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, _ARITH):
            a, b = self._const(expr.left, depth + 1), self._const(expr.right, depth + 1)
            if not (a[0] and b[0]):
                return no
            return True, a[1] or b[1] or isinstance(expr.op, ast.Div)
        if isinstance(expr, ast.Name):
            b = self._resolve(expr)
            return self._const_binding(b, depth + 1) if b is not None else no
        if isinstance(expr, ast.Attribute):
            v = expr
            while isinstance(v, ast.Attribute):
                v = v.value
            if isinstance(v, ast.Name) and v.id in self.imports and self._resolve(v) == (self.module, v.id):
                return True, True
            return no
        if isinstance(expr, ast.Call) and expr.args and not expr.keywords:
            root, last = _call_names(expr)
            pure = (last in _PURE_BUILTINS if isinstance(expr.func, ast.Name)
                    else root in self.imports)
            if pure and all(self._const(a, depth + 1)[0] for a in expr.args):
                return True, True
        return no

    def _const_binding(self, binding, depth=0):
        if binding in self._const_memo:
            return self._const_memo[binding]
        self._const_memo[binding] = (False, False)      # a cycle is not a constant
        out = self._const(self._definition(binding), depth)
        self._const_memo[binding] = out
        return out

    # ── where a use goes ─────────────────────────────────────────────────

    def _text_kind(self, node):
        """A value formatted into text: printed, logged (a log call or an error message)
        or kept as text."""
        cur = node
        while cur is not None and not isinstance(cur, ast.stmt):
            if isinstance(cur, ast.Call):
                if _is_log(cur):
                    return _LOGGED
                if _is_print(cur):
                    return _PRINTED
            cur = cur._parent
        if isinstance(cur, (ast.Raise, ast.Assert)):
            return _LOGGED
        return _TEXT

    def _escapes(self, binding) -> bool:
        """Whether a container name is handed to a computation: passed to a function
        that is not a print or a writer, unpacked, iterated or aliased."""
        for use in self.uses.get(binding, ()):
            p = use._parent
            if isinstance(p, ast.keyword):
                if p.arg is None:
                    return True
                p = p._parent
            if isinstance(p, ast.Call) and p.func is not use:
                if not (_is_print(p) or _is_log(p) or _is_dump(p) or _is_transparent(p)
                        or _call_names(p)[1] in _STORE_ATTRS):
                    return True
            elif isinstance(p, ast.Attribute) and p.attr in _ITER_ATTRS | {"copy"}:
                return True
            elif isinstance(p, (ast.Starred, ast.For, ast.comprehension)):
                return True
            elif isinstance(p, (ast.Assign, ast.AnnAssign)) and p.value is use:
                return True
        return False

    def _stored(self, container: Optional[ast.AST], key, label, top, line):
        """A value stored under `key` in the container whose root name is `container`."""
        if key is None or key in self.read_strings:
            return (_COMPUTE,)
        if isinstance(container, ast.Name):
            b = self._resolve(container)
            if b is not None and self._escapes(b):
                return (_COMPUTE,)
        return (_SAVED, top, label, line)

    def classify(self, node: ast.Name):
        """Where one use of a name goes: `("compute",)`, `("def", binding, top)` or
        `(kind, top, label, line)` with kind printed / saved / text / logged, `top` the
        outermost arithmetic expression around the name and `label` the key it is stored
        under when that expression is the whole stored value."""
        top = key = label = None
        in_seq = False
        child, cur = node, node._parent
        while cur is not None:
            if isinstance(cur, ast.BinOp):
                if isinstance(cur.op, ast.Mod) and _is_str(cur.left):
                    return (self._text_kind(cur), top, None, node.lineno)
                if in_seq or key is not None or not isinstance(cur.op, _ARITH):
                    return (_COMPUTE,)
                top = cur
            elif isinstance(cur, ast.UnaryOp):
                if not isinstance(cur.op, (ast.USub, ast.UAdd)):
                    return (_COMPUTE,)
            elif isinstance(cur, (ast.JoinedStr, ast.FormattedValue)):
                return (self._text_kind(cur), top, None, node.lineno)
            elif isinstance(cur, ast.IfExp):
                if child is cur.test:
                    return (_COMPUTE,)
            elif isinstance(cur, ast.keyword):
                pass
            elif isinstance(cur, ast.Attribute):
                call = cur._parent
                if (cur.attr in _TRANSPARENT_ATTRS and isinstance(call, ast.Call)
                        and call.func is cur and not call.args):
                    cur = call
                else:
                    return (_COMPUTE,)
            elif isinstance(cur, ast.Call):
                if child is cur.func:
                    return (_COMPUTE,)
                root, last = _call_names(cur)
                if _is_log(cur):
                    return (_LOGGED, top, None, node.lineno)
                if _is_print(cur):
                    return (_PRINTED, top, label, node.lineno)
                if last == "format" and isinstance(cur.func, ast.Attribute):
                    return (self._text_kind(cur), top, None, node.lineno)
                if _is_transparent(cur):
                    pass
                elif isinstance(cur.func, ast.Name) and last == "dict" and isinstance(child, ast.keyword):
                    if child.arg is None:
                        return (_COMPUTE,)
                    if key is None:
                        key = child.arg
                        label = key if (top is None or self._strip(child.value) is top) else None
                elif _is_dump(cur):
                    if key is not None and key in self.read_strings:
                        return (_COMPUTE,)
                    return (_SAVED, top, label, node.lineno)
                elif (last in _STORE_ATTRS and isinstance(cur.func, ast.Attribute)
                      and key is not None):
                    base = cur.func.value
                    while isinstance(base, (ast.Subscript, ast.Attribute)):
                        base = base.value
                    return self._stored(base, key, label, top, node.lineno)
                else:
                    return (_COMPUTE,)
            elif isinstance(cur, ast.Dict):
                idx = next((i for i, v in enumerate(cur.values) if v is child), None)
                if idx is None:
                    return (_COMPUTE,)
                k = cur.keys[idx]
                if key is None:
                    if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                        return (_COMPUTE,)
                    key = k.value
                    label = key if (top is None or self._strip(child) is top) else None
            elif isinstance(cur, (ast.List, ast.Tuple, ast.Set)):
                if key is None:
                    in_seq = True
            elif isinstance(cur, ast.Return):
                if key is None:
                    return (_COMPUTE,)
                return self._stored(None, key, label, top, node.lineno)
            elif isinstance(cur, (ast.Assign, ast.AnnAssign)):
                targets = cur.targets if isinstance(cur, ast.Assign) else [cur.target]
                if len(targets) != 1 or child is not cur.value:
                    return (_COMPUTE,)
                target = targets[0]
                if isinstance(target, ast.Name):
                    if key is not None:
                        return self._stored(target, key, label, top, node.lineno)
                    if in_seq:
                        return (_COMPUTE,)
                    return (_DEF, self._resolve_store(target), top)
                if isinstance(target, ast.Subscript) and not in_seq:
                    if key is None:
                        s = target.slice
                        if not (isinstance(s, ast.Constant) and isinstance(s.value, str)):
                            return (_COMPUTE,)
                        key = s.value
                        label = key if (top is None or self._strip(cur.value) is top) else None
                    base = target.value
                    while isinstance(base, (ast.Subscript, ast.Attribute)):
                        base = base.value
                    return self._stored(base, key, label, top, node.lineno)
                return (_COMPUTE,)
            else:
                return (_COMPUTE,)
            child, cur = cur, cur._parent
        return (_COMPUTE,)

    def _strip(self, expr):
        """`expr` without the type-changing calls around it."""
        while True:
            if isinstance(expr, ast.Call) and _is_transparent(expr):
                if isinstance(expr.func, ast.Attribute) and not expr.args:
                    expr = expr.func.value
                elif expr.args:
                    expr = expr.args[0]
                else:
                    return expr
            else:
                return expr

    def _resolve_store(self, target: ast.Name):
        scope = target._scope
        if target.id in scope.globals:
            scope = self.module
        return (scope, target.id)


def _has_arith(expr) -> bool:
    return any(isinstance(n, ast.BinOp) and isinstance(n.op, _ARITH) for n in ast.walk(expr))


def _text(expr) -> str:
    try:
        s = " ".join(ast.unparse(expr).split())
    except Exception:  # noqa: BLE001
        s = "<expression>"
    return s if len(s) <= MAX_EXPR else s[: MAX_EXPR - 3].rstrip() + "..."


def _find(code: str) -> List[dict]:
    tree = ast.parse(code)
    rd = _Reader(tree)
    # Candidates: names bound once to a numeric constant expression, and used.
    cand = {b for b in rd.uses if rd._const_binding(b)[0] and b[1] not in rd.embedded_names}

    def where(use):
        # Arithmetic that mixes the name with anything that is not a constant applies it
        # to that value: a computation, even when the result goes straight to a print.
        c = rd.classify(use)
        top = c[2] if c[0] == _DEF else (c[1] if len(c) > 1 else None)
        if top is not None and not rd._const(top)[0]:
            return (_COMPUTE,)
        return c

    cls = {b: [where(u) for u in rd.uses[b]] for b in cand}
    dead = set(cand)
    changed = True
    while changed:
        changed = False
        for b in list(dead):
            for c in cls[b]:
                if c[0] == _COMPUTE or (c[0] == _DEF and c[1] not in dead):
                    dead.discard(b)
                    changed = True
                    break

    def visible(b, seen=()):
        # Reaches a print, a saved entry or kept text, directly or through a name it defines.
        return any(c[0] in (_PRINTED, _SAVED, _TEXT)
                   or (c[0] == _DEF and c[1] not in seen and visible(c[1], seen + (b,)))
                   for c in cls[b])

    dead = {b for b in dead if visible(b)}
    if not dead:
        return []

    def def_line(b):
        return b[0].bound[b[1]][0][1].lineno

    groups: dict = {}

    def add(expr, label, line):
        if expr is None or not _has_arith(expr) or not rd._const(expr)[1]:
            return
        names = []
        for n in ast.walk(expr):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                nb = rd._resolve(n)
                if nb in dead and nb not in names:
                    names.append(nb)
        # Named constants that are all applied elsewhere: the expression restates, for a
        # print or a record, something the script does compute with.
        if not names and any(isinstance(n, ast.Name) and rd._resolve(n) in cand
                             for n in ast.walk(expr)):
            return
        g = groups.setdefault(ast.dump(expr), {"expr": expr, "labels": [], "lines": set(),
                                               "names": names})
        if label and label not in g["labels"]:
            g["labels"].append(label)
        g["lines"].add(line)

    for b in sorted(dead, key=def_line):
        definition = rd._definition(b)
        own_lines = [c[3] for c in cls[b] if c[0] in (_PRINTED, _SAVED, _TEXT)]
        if _has_arith(definition):
            add(definition, b[1], def_line(b))
            for line in own_lines:
                add(definition, b[1], line)
            if ast.dump(definition) in groups:
                groups[ast.dump(definition)]["self"] = b
        for c in cls[b]:
            if c[0] in (_PRINTED, _SAVED, _TEXT) and c[1] is not None:
                add(c[1], c[2], c[3])

    found = []
    for g in groups.values():
        names = sorted(g["names"], key=def_line)
        own = g.get("self")
        if own is not None and own not in names:
            names.append(own)
        if not names:
            continue
        found.append({
            "label": (g["labels"] or [None])[0],
            "expression": _text(g["expr"]),
            "lines": sorted(g["lines"]),
            "names": [{"name": b[1], "line": def_line(b)} for b in names],
            "_set": frozenset(names),
        })
    # An expression whose names are all in a larger finding adds nothing.
    kept = [f for f in found
            if not any(f["_set"] < o["_set"] for o in found)]
    kept.sort(key=lambda f: (-len(f["_set"]), f["lines"][0]))
    for f in kept:
        del f["_set"]
    return kept


def find_unapplied(code: Optional[str]) -> List[dict]:
    """The findings for one script, most names first: `{"label", "expression", "lines",
    "names": [{"name", "line"}, ...]}`. `label` is the name or the key the expression is
    stored under, or None for an expression that is only printed. `[]` for a script with
    nothing to report, an empty script or one that does not parse."""
    if not code or not code.strip():
        return []
    try:
        return _find(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    except Exception:  # noqa: BLE001: a note for the evaluator must never cost the verdict
        return []


def _join(parts: List[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def render_facts(findings: Optional[List[dict]]) -> str:
    """One line per finding for the evaluator's prompt, "" when there is none."""
    findings = [f for f in (findings or []) if isinstance(f, dict)]
    if not findings:
        return ""
    lines = []
    for f in findings[:MAX_FINDINGS]:
        at = [str(n) for n in f.get("lines", [])]
        where = ("line " if len(at) == 1 else "lines ") + ", ".join(at[:MAX_LINES]) + (
            f" and {len(at) - MAX_LINES} more" if len(at) > MAX_LINES else "")
        what = (f"`{f['label']}` = `{f['expression']}`" if f.get("label")
                else f"`{f['expression']}`")
        names = f.get("names") or []
        shown = [f"`{n['name']}` (line {n['line']})" for n in names[:MAX_NAMES]]
        if len(names) > MAX_NAMES:
            shown.append(f"{len(names) - MAX_NAMES} more")
        verb = "enters" if len(names) == 1 else "enter"
        lines.append(f"  - computed, printed or saved, never used in a result: {what} ({where}). "
                     f"{_join(shown)} {verb} no other computation of the script.")
    if len(findings) > MAX_FINDINGS:
        lines.append(f"  ({len(findings) - MAX_FINDINGS} more such expression(s) are not shown.)")
    return "\n".join(lines)


__all__ = ["MAX_FINDINGS", "MAX_LINES", "MAX_NAMES", "MAX_EXPR", "find_unapplied",
           "render_facts"]
