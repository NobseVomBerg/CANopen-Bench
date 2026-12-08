"""Symbol tables parsed from a device's own C headers.

Object indices, sub-indices and enum values are what a device's firmware
calls them; the bench should say the same thing rather than keep a second
copy that drifts. So plugins ship (or the operator drops in) the firmware
headers, and this module turns them into two lookups:

* **name → value**, so flows and test cases can write
  ``$eObjIdx_LampControl`` instead of ``0x2050``,
* **value → name**, so an object holding ``4`` reads as
  ``Running (4)`` instead of ``0x04``.

Only a small subset of C is accepted — enums, ``#define`` constants and
constant expressions over symbols already parsed. Anything else is
reported, never guessed: a table that is subtly wrong is worse than no
table, because it makes the bench write to the wrong object and then
blame the device.

Every symbol is kept twice: in the bench-wide tables, where two origins
that disagree about a name make it ambiguous, and under the origin it was
read from. The second is what two device families in one bench need — each
has its own ``eObjIdx`` with other values — and ``SymbolTables.scoped``
builds the first kind of table out of it, as one origin's own headers read
it.
"""
from __future__ import annotations

import ast
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_DOC_BRIEF = re.compile(r"///\s*(?:@brief\s*)?(.*)")
_TRAILING_DOC = re.compile(r"//!?<?\s*(.*)$")
_ENUM_OPEN = re.compile(r"^\s*(?:typedef\s+)?enum\s+(\w+)?\s*\{")
_ENUM_CLOSE = re.compile(r"^\s*\}\s*(\w+)?\s*;")
_MEMBER = re.compile(r"^\s*(\w+)\s*(?:=\s*(.+?))?\s*,?\s*$")
_DEFINE = re.compile(r"^\s*#\s*define\s+(\w+)\s+(.+?)\s*$")
_INT_SUFFIX = re.compile(r"\b(0[xX][0-9a-fA-F]+|\d+)[uUlL]+\b")
_LEADING_ZERO = re.compile(r"\b0[0-9]+\b")


class SymbolError(Exception):
    """A header the parser refuses to interpret."""


@dataclass(frozen=True)
class Symbol:
    name: str
    value: int
    table: str          # owning enum, "" for a #define
    desc: str           # the //!< comment, verbatim
    source: str         # "<origin>/<file>", e.g. "acme/objects.h"
    line: int

    @property
    def origin(self) -> str:
        return self.source.split("/", 1)[0]


@dataclass
class SymbolTables:
    """Everything parsed, plus what could not be. Lookups are by bare name;
    a name defined twice with different values is dropped from the bare
    index and stays reachable only as ``origin:NAME`` — quietly picking one
    of two definitions is how a bench ends up writing to the wrong object.

    These are the bench-wide tables: every origin merged, which is the
    right answer for what belongs to no origin in particular. What belongs
    to one — a plugin's own hooks, test cases and devices — asks ``scoped``.
    """

    by_name: dict[str, Symbol] = field(default_factory=dict)
    tables: dict[str, dict[str, Symbol]] = field(default_factory=dict)
    #: table name -> its /// @brief line. What a table *is* often lives only
    #: in that sentence, and a plugin deriving field descriptions from the
    #: headers needs it — "Flagregister ..." is a machine-readable fact
    #: about the table that nothing else in the file states.
    descriptions: dict[str, str] = field(default_factory=dict)
    #: what could not be read, and one origin's own headers contradicting each
    #: other. Two origins that disagree are no error: that is two device
    #: families, recorded in ``ambiguous`` and reported once by the bench
    errors: list[str] = field(default_factory=list)
    ambiguous: dict[str, list[Symbol]] = field(default_factory=dict)
    #: origin -> every symbol it defines, in the order read. The merge above
    #: loses who said what, and ``scoped`` needs exactly that.
    origins: dict[str, list[Symbol]] = field(default_factory=dict, repr=False)
    #: origin -> table -> its brief, for the same reason as ``origins``
    briefs: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    #: origin -> its scope, built once: asked for per trace frame and per row
    _scopes: dict[str, SymbolTables] = field(default_factory=dict, repr=False, compare=False)

    def value(self, name: str) -> int:
        """Resolve a symbol, optionally qualified as ``origin:NAME``.
        Raises SymbolError with a usable message — callers surface it at
        parse time, not mid-run."""
        origin, _, bare = name.rpartition(":")
        if origin:
            for sym in self.origins.get(origin, []):
                if sym.name == bare:
                    return sym.value
            for sym in self.ambiguous.get(bare, []) + [self.by_name.get(bare)]:
                if sym is not None and sym.origin == origin:
                    return sym.value
            raise SymbolError(f'unknown symbol "{name}"')
        if bare in self.ambiguous:
            where = ", ".join(sorted(s.source for s in self.ambiguous[bare]))
            raise SymbolError(f'"{bare}" is defined differently in {where} — '
                              f'qualify it as <origin>:{bare}')
        sym = self.by_name.get(bare)
        if sym is None:
            raise SymbolError(f'unknown symbol "{bare}"')
        return sym.value

    def name(self, table: str, value: int) -> str:
        """Reverse lookup inside one table, or "" when it has no such value.
        First definition wins: a composed table often aliases a plain
        one (``eLampState_RedOff = eLamp_Off``), and the first name is the
        one worth showing."""
        for sym in self.tables.get(table, {}).values():
            if sym.value == value:
                return sym.name
        return ""

    def describe(self, name: str) -> str:
        sym = self.by_name.get(name.rpartition(":")[2])
        return sym.desc if sym else ""

    def summary(self) -> dict:
        return {"tables": len(self.tables), "symbols": len(self.by_name),
                "errors": list(self.errors)}

    def scoped(self, origin: str) -> SymbolTables:
        """The tables as one origin's own headers read them.

        The merged tables are one answer for the whole bench, and with two
        device families on it that answer suits neither: each has an
        ``eObjIdx`` and a screen table of its own, the same names with other
        values, so a name stops resolving bare and a reverse lookup lands in
        whichever family was read last. A scope is the view the origin would
        have had alone. Its own definitions win outright, and another
        origin's symbol is visible only where the own origin defines neither
        that name nor that symbol's table — the table is the unit, because
        taking a neighbour's members into a table of the same name is how a
        dropdown comes to offer choices its device never had.

        It is also what keeps a plugin's own files loading when something
        else defines the same names: another family, or the directory an
        uninstalled plugin left behind in the workspace. Read from the merged
        tables those names are ambiguous, and the plugin's own test cases
        would stop loading for want of a prefix they were never written
        with.

        An origin that has no symbols, or a bench with only one origin, has
        nothing to be told apart from: the merged tables come back as they
        are.
        """
        own = self.origins.get(origin)
        if not own or len(self.origins) < 2:
            return self
        hit = self._scopes.get(origin)
        if hit is not None:
            return hit
        scope = SymbolTables(origins=self.origins, briefs=self.briefs)
        for sym in own:
            _add(scope, sym)
        names = {sym.name for sym in own}
        defined = {sym.table for sym in own} - {""}   # a #define has no table
        for other, symbols in self.origins.items():
            if other == origin:
                continue
            for sym in symbols:
                if sym.name not in names and sym.table not in defined:
                    _add(scope, sym)
        for other, briefs in self.briefs.items():
            if other != origin:
                scope.descriptions.update(
                    {table: text for table, text in briefs.items() if table not in defined})
        scope.descriptions.update(self.briefs.get(origin, {}))
        self._scopes[origin] = scope
        return scope


def _add(tables: SymbolTables, sym: Symbol) -> None:
    """One symbol into the merged tables: its enum, and the bare index —
    where a second, different definition of a name takes it out again.

    A name already refused stays refused. Dropped from the index, it would
    otherwise be free for a third definition to claim, and the bare name
    would resolve again — to whichever origin happened to be read last.

    Such a clash is an error only where the new definition contradicts one
    of the same origin: that origin's headers disagree with themselves, and
    nothing can be scoped away there. Between two origins it is what two
    device families look like. ``ambiguous`` is the record, ``value()``
    still refuses the bare name with the full explanation where one is
    used, and the bench reports it in one line rather than once per name
    (``Bench._load_symbols``).
    """
    if sym.table:
        tables.tables.setdefault(sym.table, {})[sym.name] = sym
    listed = tables.ambiguous.get(sym.name)
    if listed is not None:
        # what this origin has said before: a value it already said is not
        # news, and one that only another origin said does not excuse it
        own = [known for known in listed if known.origin == sym.origin]
        if own and all(known.value != sym.value for known in own):
            tables.errors.append(
                f'"{sym.name}" defined as {own[-1].value} in {own[-1].source} and '
                f"{sym.value} in {sym.source} — qualify it as <origin>:{sym.name}")
        listed.append(sym)
        return
    prev = tables.by_name.get(sym.name)
    if prev is None:
        tables.by_name[sym.name] = sym
    elif prev.value != sym.value:
        tables.ambiguous.setdefault(sym.name, []).extend([prev, sym])
        del tables.by_name[sym.name]
        if prev.origin == sym.origin:
            tables.errors.append(
                f'"{sym.name}" defined as {prev.value} in {prev.source} and '
                f"{sym.value} in {sym.source} — qualify it as <origin>:{sym.name}")


# -- expression evaluation --------------------------------------------------

_BINOPS = {
    ast.LShift: lambda a, b: a << b, ast.RShift: lambda a, b: a >> b,
    ast.BitOr: lambda a, b: a | b, ast.BitAnd: lambda a, b: a & b,
    ast.BitXor: lambda a, b: a ^ b, ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
}


def _normalize_int_literals(expr: str) -> str:
    """C integer literals to Python ones.

    Leading zeros are the interesting case: ``0755`` is octal in C and a
    syntax error in Python, and ``08150815`` is neither — a C compiler
    rejects it too. Refusing beats picking a reading for a number the tool
    is about to write to a device.
    """
    expr = _INT_SUFFIX.sub(r"\1", expr)  # 0x10U, 1UL -> 0x10, 1

    def octal(m: re.Match) -> str:
        digits = m.group(0)
        if any(d in "89" for d in digits[1:]):
            raise SymbolError(f'"{digits}" is not a valid octal literal '
                              "(leading zero, but contains 8 or 9)")
        return str(int(digits, 8))

    return _LEADING_ZERO.sub(octal, expr)


def _evaluate(expr: str, known: dict[str, Symbol]) -> int:
    """A constant expression over already-parsed symbols.

    Real headers need this: a composed state written as
    ``(eLamp_Off << 8)`` makes a literal-only reader reject the whole file.
    Everything beyond
    integers, the listed operators and known names is refused — no macro
    expansion, no calls, and an unresolvable name is an error rather than a
    zero.
    """
    try:
        tree = ast.parse(_normalize_int_literals(expr.strip()), mode="eval")
    except SyntaxError as exc:
        raise SymbolError(f'cannot read the value "{expr.strip()}" ({exc.msg})') from exc

    def walk(node: ast.AST) -> int:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in known:
                raise SymbolError(f'"{expr.strip()}" refers to unknown symbol "{node.id}"')
            return known[node.id].value
        if isinstance(node, ast.BinOp) and isinstance(node.op, tuple(_BINOPS)):
            return _BINOPS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.Invert)):
            operand = walk(node.operand)
            return -operand if isinstance(node.op, ast.USub) else ~operand
        raise SymbolError(f'"{expr.strip()}" is more than a constant expression')

    return walk(tree)


# -- parsing ----------------------------------------------------------------

_ENUM = re.compile(r"(?:typedef\s+)?enum\s+(\w+)?\s*\{(.*?)\}\s*(\w+)?\s*;", re.S)
_DEFINE = re.compile(r"^[ \t]*#[ \t]*define[ \t]+(\w+)[ \t]+(.+?)[ \t]*$", re.M)
_LINE_COMMENT = re.compile(r"//.*$")


def _strip_comments(text: str) -> str:
    """Block comments out, newlines kept, so reported line numbers stay
    the ones a person sees in an editor."""
    return _BLOCK_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def _members(body: str, first_line: int):
    """Enum body to (name, expression, description, line).

    Members are split on commas rather than on newlines: `enum eKey { A, B }`
    on one line is ordinary C, and a parser that only understands one member
    per line would silently see nothing at all. A line's trailing //!<
    comment describes the last member on that line, which is how these
    headers are written.
    """
    for offset, raw in enumerate(body.splitlines()):
        line = first_line + offset
        code = _LINE_COMMENT.sub("", raw)
        desc = _TRAILING_DOC.sub(r"\1", raw[len(code):]).strip() if len(code) < len(raw) else ""
        parts = [p.strip() for p in code.split(",")]
        entries = [p for p in parts if p]
        for i, part in enumerate(entries):
            name, sep, expr = part.partition("=")
            if not name.strip().isidentifier():
                continue
            yield (name.strip(), expr.strip() if sep else "",
                   desc if i == len(entries) - 1 else "", line)


def _brief_above(text: str, start: int) -> str:
    """The /// comment block immediately above an enum, joined into one
    line. Blank lines and other code end the block."""
    lines = text[:start].splitlines()
    out: list[str] = []
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            if out:
                break
            continue
        brief = _DOC_BRIEF.match(stripped)
        if not brief:
            break
        out.insert(0, brief.group(1).strip())
    return " ".join(out).strip()


def table_briefs(text: str) -> dict[str, str]:
    """Table name -> its /// @brief, for every enum in one header."""
    text = _strip_comments(text)
    out: dict[str, str] = {}
    for match in _ENUM.finditer(text):
        name = match.group(3) or match.group(1) or ""
        brief = _brief_above(text, match.start())
        if name and brief:
            out[name] = brief
    return out


def parse_header(text: str, source: str) -> tuple[list[Symbol], list[str]]:
    """One header to symbols. Returns (symbols, errors); a bad member costs
    that member, not the file, so one unreadable constant does not take a
    whole enum with it."""
    text = _strip_comments(text)
    symbols: list[Symbol] = []
    errors: list[str] = []
    known: dict[str, Symbol] = {}

    def add(name: str, expr: str, desc: str, line: int, table: str) -> None:
        try:
            value = _evaluate(expr, known) if expr else running[0]
        except SymbolError as exc:
            errors.append(f"{source}:{line}: {exc}")
            return
        sym = Symbol(name, value, table, desc, source, line)
        symbols.append(sym)
        known[name] = sym
        running[0] = value + 1

    running = [0]
    for match in _ENUM.finditer(text):
        # `typedef enum eFoo { … } eFoo;` names the table twice; anonymous
        # enums are named only at the closing brace
        table = match.group(3) or match.group(1) or ""
        first_line = text[:match.start(2)].count("\n") + 1
        running[0] = 0
        for name, expr, desc, line in _members(match.group(2), first_line):
            add(name, expr, desc, line, table)

    enum_spans = [(m.start(), m.end()) for m in _ENUM.finditer(text)]
    for match in _DEFINE.finditer(text):
        if any(lo <= match.start() < hi for lo, hi in enum_spans):
            continue
        body = _LINE_COMMENT.sub("", match.group(2)).strip()
        tail = match.group(2)[len(body):]
        line = text[:match.start()].count("\n") + 1
        running[0] = 0
        add(match.group(1), body, _TRAILING_DOC.sub(r"\1", tail).strip(), line, "")

    return symbols, errors


def load_symbols(dirs: list[tuple[str, Path]]) -> SymbolTables:
    """Parse every ``*.h`` under each (origin, directory). ``origin`` labels
    where a header came from — the plugin name — and qualifies a symbol when
    two origins disagree about it. What each origin said is kept as well as
    the merge (``SymbolTables.origins``), so that ``scoped`` can give it
    back as that origin reads it."""
    tables = SymbolTables()
    for origin, directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.h")):
            source = f"{origin}/{path.name}"
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                tables.errors.append(f"{source}: unreadable — {exc}")
                continue
            symbols, errors = parse_header(text, source)
            tables.errors.extend(errors)
            briefs = table_briefs(text)
            tables.descriptions.update(briefs)
            tables.briefs.setdefault(origin, {}).update(briefs)
            for sym in symbols:
                tables.origins.setdefault(origin, []).append(sym)
                _add(tables, sym)
    return tables
