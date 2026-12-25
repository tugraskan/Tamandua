"""Which statements can have set the value a statement reads.

``trace_variable`` lists every assignment to a path. Most of them cannot be what
one given line reads: ``xx`` in ``nut_nminrl`` is set five times for five
purposes, and ``hnb_d(j)%denit`` is zeroed at the top of the routine that then
adds to it. :class:`Flow` answers for one read, in one routine, on one line:

``before``          set earlier in the same routine
``loop``            set later in a loop both are in, so by an earlier pass
``earlier_call``    set later in the routine, and kept until it is called again
``call``            set by a routine called earlier with it as an argument
``argument``        passed in by a caller
``other_routine``   set elsewhere, in a routine that shares it
``input``           filled by a READ
``default``         the declared initial value, when nothing else sets it

An assignment is dropped only on evidence, and counted when it is:
``overwritten`` (another assignment to the same element always runs in between),
``other_element`` (different literal subscripts), ``other_branch``, or
``not_kept`` (a local that is not saved). The one definition left is ``proven``
when it always runs before the read. Everything else is a ``candidate``.

Names are settled by :mod:`tamandua.index.names`. A name it cannot settle is a
gap, not a match.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, Iterable

from tamandua.index.build import _under, field_path, path_prefixes
from tamandua.index.claims import CallSite, call_sites
from tamandua.index.context import ContextRegion
from tamandua.index.follow import Update, _arguments, _updates, names_in
from tamandua.index.names import ARGUMENT, LOCAL, MODULE_VARIABLE, UNDECLARED, Binding
from tamandua.index.output_columns import _entity_initial
from tamandua.index.layouts import _Entity, _type_name
from tamandua.index.output_trace_terms import ANY, VARIABLES, Element, Read, element_of, path_of, spell
from tamandua.index.pinned import PinnedSource, Scope, Unverifiable
from tamandua.index.reads import _DO_COUNTED, _LABEL, _assignment, _closing, split_top_level

PROVEN, CANDIDATE = "proven", "candidate"
#: Strongest evidence first; the order definitions are listed and followed in.
ORDER = ("before", "loop", "call", "argument", "input", "default", "earlier_call", "other_routine")
#: Calls entered inside each other, before the calling routine is forgotten.
MAX_FRAMES = 6

_JUMP = re.compile(r"\bgo\s*to\b|^entry\b|^assign\b|^(?:else\s*)?if\s*\(.*\)\s*\d+\s*(?:,|$)", re.IGNORECASE)
_LEAVE = re.compile(r"(?:^|\)\s*)return\b", re.IGNORECASE)
_SAVE = re.compile(r"^save\b\s*(?:::)?\s*(.*)$", re.IGNORECASE)
_EQUIVALENCE = re.compile(r"^(?:equivalence|common)\b", re.IGNORECASE)
_RESULT = re.compile(r"\bresult\s*\(\s*([a-z_]\w*)\s*\)", re.IGNORECASE)
_WORD = re.compile(r"[a-z_]\w*")
_GUARDED_READ = re.compile(r"\)\s*read\s*\(", re.IGNORECASE)
#: Statements that set a variable without assigning it: ``iostat=eof``, an answer
#: to INQUIRE, a WRITE into a character variable or a READ out of one.
_IO_WORD = re.compile(r"(?:^|\)\s*)(?:read|write|open|close|inquire|rewind|backspace|endfile|flush|allocate|deallocate)"
                      r"\s*\(", re.IGNORECASE)
_ANSWER = re.compile(r"\b(?:iostat|iomsg|stat|errmsg|newunit|size|exist|opened|number|named|name|nextrec|recl|pos"
                     r"|access|form|action)\s*=\s*([a-z_]\w*(?:\s*\([^()]*\))?(?:\s*%\s*[a-z_]\w*(?:\s*\([^()]*\))?)*)",
                     re.IGNORECASE)
_INTERNAL = re.compile(r"(?:^|\)\s*)write\s*\(\s*(?:unit\s*=\s*)?([a-z_]\w*(?:\s*\([^()]*\))?"
                       r"(?:\s*%\s*[a-z_]\w*(?:\s*\([^()]*\))?)*)\s*,", re.IGNORECASE)


@dataclass(frozen=True)
class Frame:
    """A call the trace went into, so an argument leads back to that call alone."""

    caller: str
    line: int
    callee: str
    number: int = 0
    #: What an operator hands its function, as written.
    operands: tuple[str, ...] | None = None


Frames = tuple[Frame, ...]


@dataclass(frozen=True)
class Spot:
    """One read to explain. ``at_exit`` asks for the value when the routine ends."""

    element: Element
    procedure: str
    line: int
    frames: Frames = ()
    at_exit: bool = False


@dataclass(frozen=True)
class Definition:
    """One statement that can have set the value."""

    kind: str  # assign, pointer, input, io_answer, call, argument, default, loop_index, parameter
    procedure: str
    line: int
    #: The variable set, as written there.
    target: Element
    #: Components of the value beneath ``target``.
    suffix: Element = ()
    expression: str = ""
    statement: str = ""
    frames: Frames = ()
    file: str | None = None
    callee: str | None = None
    number: int = 0
    dummy: str | None = None

    @property
    def key(self) -> tuple:
        return (self.kind, self.procedure.lower(), self.line, spell(self.target), spell(self.suffix), self.frames,
                self.callee, self.number, self.dummy, self.expression)


@dataclass(frozen=True)
class Reach:
    definition: Definition
    how: str
    #: Why this is not proven; empty when it is.
    doubts: tuple[str, ...] = ()
    link: str = CANDIDATE


@dataclass
class Value:
    """The variable a spot reads, and everything that can have set it."""

    spot: Spot
    binding: Binding
    info: dict[str, Any] = field(default_factory=dict)
    reaches: list[Reach] = field(default_factory=list)
    dropped: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    gaps: list[dict[str, Any]] = field(default_factory=list)
    problem: str | None = None
    #: Nothing is sure to replace the declared initial value before the read.
    unset: bool = False

    @property
    def key(self) -> tuple:
        return (self.binding.key, tuple((name, tuple(item if item.isdigit() else "*" for item in subs or ()))
                                        for name, subs in self.spot.element[1:]),
                self.spot.frames if self.binding.kind != MODULE_VARIABLE else (), self.problem,
                frozenset((item.definition.key, item.how, item.link, item.doubts) for item in self.reaches))


@dataclass(frozen=True)
class _Site:
    definition: Definition
    #: Sets the whole of what is asked for, not part of it.
    whole: bool = True
    note: str = ""


def _literal_conflict(one: Element, other: Element) -> bool:
    return any(mine and theirs and len(mine) == len(theirs) and any(
        a.isdigit() and b.isdigit() and int(a) != int(b) for a, b in zip(mine, theirs))
        for (_, mine), (_, theirs) in zip(one, other))


def _constructs(regions: Iterable[ContextRegion]) -> dict[int, int]:
    """Each branch taken, as the line its construct opens on and the branch's own line."""
    found: dict[int, int] = {}
    select: list[ContextRegion] = []
    for region in regions:
        if region.kind in ("if", "else if", "else"):
            found[region.prior_tests_false[0].line if region.prior_tests_false else region.line] = region.line
        elif region.kind == "select case":
            select.append(region)
        elif region.kind in ("case", "case default") and select:
            found[select[-1].line] = region.line
    return found


class Flow:
    def __init__(self, pinned: PinnedSource):
        self.pinned, self.index, self.names = pinned, pinned.index, pinned.names
        self._by_path: dict[str, dict[tuple[int, str], list[Update]]] = {}
        self._sites_found: dict[tuple, tuple[list[_Site], list[dict[str, Any]], int]] = {}
        self._may_write: dict[tuple[str, str, str], bool] = {}
        self._closures: dict[str, frozenset[str]] = {}
        self._calls_found: dict[tuple[str, str], list[CallSite]] = {}
        self._jumps: dict[str, bool] = {}
        self.work = 0

    # ------------------------------------------------------------- tables

    @cached_property
    def _calls_at(self) -> dict[str, list[tuple[int, str]]]:
        """Every call a routine makes, ``(line, callee)``."""
        found: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for name, proc in self.index.procedures.items():
            for site in proc.called_at:
                caller, _, line = site.rpartition(":")
                found[caller.lower()].append((int(line), name))
        return found

    @cached_property
    def _touched(self) -> dict[str, set[str]]:
        """Paths each routine assigns or reads from a file."""
        found: dict[str, set[str]] = defaultdict(set)
        for path, sites in self.index.writers.items():
            for site in sites:
                found[site.rpartition(":")[0].lower()].add(path)
        for path, entries in self.index._writer_paths().reads.items():
            for _, site, _, _ in entries:
                found[site.rpartition(":")[0].lower()].add(path)
        return found

    @cached_property
    def _passed(self) -> dict[str, list[tuple[str, int, str]]]:
        """Paths passed to a routine: path -> ``(procedure, line, callee)``."""
        found: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for path, reads in self.index.reads.items():
            for read in reads:
                if read.kind in ("call_argument", "function_argument") and read.detail:
                    found[path].append((read.procedure, read.line, read.detail))
        return found

    @cached_property
    def _answers(self) -> dict[str, list[tuple[str, int, Element, str]]]:
        """Variables set by an I/O or ALLOCATE statement other than by reading into them."""
        candidates = {name for name, text in self.pinned._folded.items()
                      if _ANSWER.search(text) or _INTERNAL.search(text) or _GUARDED_READ.search(text)}
        found: dict[str, list[tuple[str, int, Element, str]]] = defaultdict(list)
        for proc in self.index.procedures.values():
            file = self.pinned.file(proc.path)
            if file not in candidates:
                continue
            try:
                scope = self.pinned.scope(proc.name)
            except Unverifiable:
                continue
            for item in scope.statements:
                text = _LABEL.sub("", item.text)
                if _IO_WORD.search(text):
                    names = {*_ANSWER.findall(text), *_INTERNAL.findall(text)}
                    # The facts do not list a READ behind a one-line IF.
                    if (match := _GUARDED_READ.search(text)) and (proc.name.lower(), item.line) not in self._read_lists:
                        close = _closing(text, match.end() - 1)
                        names.update(split_top_level(text[close + 1:]) if close is not None else ())
                    for name in names:
                        if element := element_of(name):
                            found[path_of(element)].append((proc.name, item.line, element, item.text))
        return found

    @cached_property
    def _read_lists(self) -> dict[tuple[str, int], list[str]]:
        found: dict[tuple[str, int], list[str]] = defaultdict(list)
        for uses in self.index.io_by_file.values():
            for use in uses:
                if use.op == "read":
                    found[use.procedure.lower(), use.line].extend(use.fields)
        return found

    @cached_property
    def _loops(self) -> dict[str, list[tuple[str, int, str]]]:
        found: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for loops in self.index.loops.values():
            for loop in loops:
                if loop.index:
                    found[loop.index.lower()].append((loop.procedure, loop.line, loop.header))
        return found

    @cached_property
    def _pointers(self) -> list[tuple[str, int, str, Element, str]]:
        """Every ``p => target``: procedure, line, pointer path, target, statement."""
        found = []
        for path, rows in self.index.writer_statements.items():
            for row in rows:
                assigned = _assignment(_LABEL.sub("", row.raw)) if "=>" in row.raw else None
                target = element_of(assigned[2]) if assigned and assigned[1] == "=>" else None
                if target:
                    found.append((row.procedure, row.line, path, target, row.raw))
        return found

    def updates(self, scope: Scope) -> dict[tuple[int, str], list[Update]]:
        name = scope.proc.name.lower()
        if name not in self._by_path:
            rows: dict[tuple[int, str], list[Update]] = defaultdict(list)
            for item in _updates(scope, names_in(self.index, scope)):
                rows[item.item.line, item.path].append(item)
            self._by_path[name] = rows
        return self._by_path[name]

    def closure(self, name: str) -> frozenset[str]:
        """A routine and everything it can call."""
        if name not in self._closures:
            seen, waiting = {name}, [name]
            while waiting:
                for _, callee in self._calls_at.get(waiting.pop(), ()):
                    if callee not in seen:
                        seen.add(callee)
                        waiting.append(callee)
            self._closures[name] = frozenset(seen)
        return self._closures[name]

    def calls(self, caller: str, callee: str) -> list[CallSite]:
        """The calls one routine makes to another, or :class:`Unverifiable`."""
        key = caller.lower(), callee.lower()
        if key not in self._calls_found:
            found = call_sites(self.pinned, self.pinned.scope(caller), callee)
            if found.refusal:
                raise Unverifiable(found.refusal["reason"], found.refusal["message"])
            self._calls_found[key] = found.sites
        return self._calls_found[key]

    def irregular(self, scope: Scope) -> bool:
        """Whether a routine can jump, so that line order proves nothing."""
        name = scope.proc.name.lower()
        if name not in self._jumps:
            self._jumps[name] = any(_JUMP.search(_LABEL.sub("", item.text)) or _EQUIVALENCE.match(item.text)
                                    for item in scope.statements)
        return self._jumps[name]

    # ---------------------------------------------------------- declarations

    def info(self, binding: Binding, element: Element) -> dict[str, Any]:
        """Type, unit and meaning as declared, for the component asked about."""
        index = self.index
        if binding.kind == MODULE_VARIABLE:
            item: Any = index.module_variables.get((binding.owner or "", binding.name))
        else:
            proc = index.procedure(binding.owner or "")
            item = next((entry for entry in [*proc.arguments, *proc.locals] if entry.name.lower() == binding.name),
                        None) if proc else None
        at, initial = binding.at, getattr(item, "initial", None)
        for name, _ in element[1:]:
            derived = index.derived_type(_type_name(getattr(item, "vartype", None)) or "")
            item = next((entry for entry in derived.fields if entry.name.lower() == name), None) if derived else None
            if item is None:
                return {}
            at = item.location
            initial = _entity_initial(_Entity(item.name, item.vartype, item.declaration, None, None, item.location))
        if item is None:
            return {}
        row = {"type": item.vartype, "unit": item.units, "meaning": item.description, "declared_at": at,
               "initial": initial, "declaration": item.declaration}
        return {key: value for key, value in row.items() if value}

    def _constant(self, binding: Binding) -> bool:
        if binding.kind == MODULE_VARIABLE:
            item = self.index.module_variables.get((binding.owner or "", binding.name))
            return bool(item and item.is_parameter)
        proc = self.index.procedure(binding.owner or "")
        return any(item.name.lower() == binding.name and re.search(
            r"\bparameter\b", (item.declaration or "").partition("::")[0], re.IGNORECASE)
            for item in (proc.locals if proc else ()))

    def _kept(self, scope: Scope, binding: Binding, info: dict[str, Any]) -> bool:
        """Whether a variable holds its value from one call to the next."""
        if binding.kind == MODULE_VARIABLE:
            return True
        if binding.kind == ARGUMENT:
            return False
        proc = self.index.procedure(binding.owner or "")
        item = next((entry for entry in (proc.locals if proc else ()) if entry.name.lower() == binding.name), None)
        # In Fortran an initial value in a declaration implies SAVE.
        if item is None or item.initial or re.search(r"\bsave\b", (item.declaration or "").partition("::")[0], re.I):
            return True
        for statement in scope.statements:
            if saved := _SAVE.match(statement.text):
                if not saved.group(1).strip() or binding.name in _WORD.findall(saved.group(1).lower()):
                    return True
        return False

    def result_name(self, scope: Scope) -> str:
        header = next((item.text for item in self.pinned.statements(scope.file) if item.line == scope.start), "")
        found = _RESULT.search(header)
        return (found.group(1) if found else scope.proc.name).lower()

    # -------------------------------------------------------------- writers

    def may_write(self, callee: str, dummy: str, below: str, active: frozenset = frozenset()) -> bool:
        """Whether a routine can change an argument, or a component ``below`` it."""
        key = callee.lower(), dummy.lower(), below
        if key in self._may_write:
            return self._may_write[key]
        proc = self.index.procedure(callee)
        if proc is None or key in active:
            return False
        item = next((entry for entry in proc.arguments if entry.name.lower() == key[1]), None)
        if item is None or re.search(r"\bintent\s*\(\s*in\s*\)", item.declaration or "", re.IGNORECASE):
            self._may_write[key] = False
            return False
        path = f"{key[1]}%{below}" if below else key[1]

        def related(other: str) -> bool:
            return other == path or other.startswith(f"{path}%") or path.startswith(f"{other}%")

        found = any(related(other) for other in self._touched.get(key[0], ()))
        for other, line, inner in [] if found else self._passes(key[0]):
            if related(other) and self.index.procedure(inner):
                for row, rest in self._routes(callee, line, inner, path):
                    found = found or self.may_write(inner, row["dummy"], rest, active | {key})
        if not active or found:
            self._may_write[key] = found
        return found

    @cached_property
    def _passes_by(self) -> dict[str, list[tuple[str, int, str]]]:
        found: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for path, rows in self._passed.items():
            for procedure, line, callee in rows:
                found[procedure.lower()].append((path, line, callee))
        return found

    def _passes(self, procedure: str) -> list[tuple[str, int, str]]:
        return self._passes_by.get(procedure, [])

    def _routes(self, caller: str, line: int, callee: str, path: str) -> list[tuple[dict[str, Any], str]]:
        """Each argument of a call that carries ``path``, and what is left of it beneath the dummy."""
        proc, rows = self.index.procedure(callee), []
        try:
            sites = self.calls(caller, callee)
        except Unverifiable:
            return []
        for site in sites:
            if site.statement.line != line or proc is None:
                continue
            for number, reference in enumerate(site.references):
                for row in _arguments(proc, reference)[0]:
                    actual = field_path(row["actual"])
                    if actual and (path == actual or path.startswith(f"{actual}%")):
                        rows.append(({**row, "number": number, "statement": site.statement.text}, path[len(actual) + 1:]))
        return rows

    def _sites(self, scope: Scope, binding: Binding, element: Element) -> tuple[list[_Site], list[dict[str, Any]], int]:
        """Every statement in the tree that sets this variable, wherever it is.

        The third value counts statements that set *another* variable spelled
        the same, so what was told apart is not hidden.
        """
        path = path_of(element)
        key = binding.key, path
        if key in self._sites_found:
            return self._sites_found[key]
        rest = path.partition("%")[2]
        roots = self.names.import_spellings(binding.name) if binding.kind == MODULE_VARIABLE else [binding.name]
        sites: list[_Site] = []
        gaps: list[dict[str, Any]] = []
        shadowed = 0
        for root in roots:
            mine = f"{root}%{rest}" if rest else root
            sites_, gaps_, shadowed_ = self._spelled(binding, mine)
            sites.extend(sites_)
            gaps.extend(gaps_)
            shadowed += shadowed_
        for procedure, line, pointer, target, statement in self._pointers:
            aimed = path_of(target)
            if target[0][0] != binding.name or not (path == aimed or path.startswith(f"{aimed}%")):
                continue
            here = self._scope(procedure, gaps)
            if here is None or self.names.resolve(here, target[0][0]).key != binding.key:
                continue
            through = self.names.resolve(here, pointer.partition("%")[0])
            if through.kind not in VARIABLES or through.key == binding.key:
                continue
            below = path[len(aimed):]
            for site in self._spelled(through, pointer + below)[0]:
                if site.definition.kind != "pointer":
                    sites.append(replace(site, whole=False, note=f"written through pointer {pointer} "
                                         f"({here.file}:{line}), which may point elsewhere"))
        unique: dict[tuple, _Site] = {}
        for site in sites:
            unique.setdefault(site.definition.key, site)
        self._sites_found[key] = list(unique.values()), gaps, shadowed
        return self._sites_found[key]

    def _scope(self, procedure: str, gaps: list[dict[str, Any]]) -> Scope | None:
        try:
            return self.pinned.scope(procedure)
        except Unverifiable as problem:
            gaps.append({"gap": "routine", "procedure": procedure, **problem.json()})
            return None

    def _spelled(self, binding: Binding, path: str) -> tuple[list[_Site], list[dict[str, Any]], int]:
        index, root = self.index, path.partition("%")[0]
        paths = index._writer_paths()
        related = [*path_prefixes(path), *_under(paths.writer_keys, path)]
        gaps: list[dict[str, Any]] = []
        sites: list[_Site] = []
        shadowed = 0
        verdicts: dict[str, Scope | None] = {}
        # Only the routines of one file can see a local of one of them.
        home = None if binding.kind == MODULE_VARIABLE else index.procedure(binding.owner or "")

        def owner(procedure: str) -> Scope | None:
            """The routine, when ``root`` is this variable there."""
            nonlocal shadowed
            name = procedure.lower()
            if home is not None and getattr(index.procedure(name), "path", None) != home.path:
                return None
            if name not in verdicts:
                self.work += 1
                verdicts[name] = None
                scope = self._scope(procedure, gaps)
                found = self.names.resolve(scope, root) if scope else None
                if scope and found and found.key == binding.key:
                    verdicts[name] = scope
                elif scope and found and found.kind not in (*VARIABLES, UNDECLARED):
                    gaps.append({"gap": "unsettled_name", "procedure": scope.proc.name, "variable": path,
                                 "message": f"{root} is set in {scope.proc.name}, and whether it is this variable is "
                                            f"not settled: {found.describe()}"})
                elif scope:
                    shadowed += 1
            return verdicts[name]

        def below(target: str) -> Element:
            return tuple((name, None) for name in path[len(target) + 1:].split("%") if name)

        for target in related:
            for site in dict.fromkeys(index.writers.get(target, ())):
                procedure, _, text = site.rpartition(":")
                scope = owner(procedure)
                if scope is None:
                    continue
                line, partial = int(text), len(target) > len(path)
                rows = self.updates(scope).get((line, target), [])
                for row in rows:
                    written = element_of(row.target)
                    if written is not None:
                        sites.append(_Site(Definition("assign", scope.proc.name, line, written, below(target),
                                                      row.expression, row.item.text), not partial))
                if rows:
                    continue
                pointed = next((item for item in self._pointers if item[0].lower() == scope.proc.name.lower()
                                and item[1] == line and item[2] == target), None)
                if pointed:
                    written = element_of(target) or ()
                    sites.append(_Site(Definition("pointer", scope.proc.name, line, written, below(target),
                                                  spell(pointed[3]), pointed[4]), not partial))
                else:
                    gaps.append({"gap": "statement", "at": f"{scope.file}:{line}", "variable": target,
                                 "message": "The form of this assignment is not read."})
            for _, site, _, file in paths.reads.get(target, ()):
                procedure, _, text = site.rpartition(":")
                scope = owner(procedure)
                if scope is not None:
                    written = self._read_item(scope, int(text), target)
                    sites.append(_Site(Definition(
                        "input", scope.proc.name, int(text), written, below(target), file=file,
                        statement=self._statement(scope, int(text), "read")), len(target) <= len(path)))
            for procedure, line, written, statement in self._answers.get(target, ()):
                if (scope := owner(procedure)) is not None:
                    sites.append(_Site(Definition("io_answer", scope.proc.name, line, written, below(target),
                                                  statement=statement), len(target) <= len(path)))
            for procedure, line, callee in self._passed.get(target, ()):
                if len(target) > len(path):
                    continue
                if index.procedure(callee) is None:
                    if (scope := owner(procedure)) is not None:
                        gaps.append({"gap": "outside_routine", "at": f"{scope.file}:{line}", "message":
                                     f"{target} is passed to {callee}, which is not in the facts and could set it."})
                    continue
                if (scope := owner(procedure)) is None:
                    continue
                for row, rest in self._routes(procedure, line, callee, path):
                    if field_path(row["actual"]) == target and self.may_write(callee, row["dummy"], rest):
                        sites.append(_Site(Definition(
                            "call", scope.proc.name, line, element_of(row["actual"]) or (), below(target),
                            statement=row["statement"], callee=index.procedure(callee).name, number=row["number"],
                            dummy=row["dummy"].lower())))
        if "%" not in path:
            for procedure, line, header in self._loops.get(root, ()):
                if (scope := owner(procedure)) is not None:
                    sites.append(_Site(Definition("loop_index", scope.proc.name, line, ((root, None),),
                                                  expression=header, statement=header)))
        return sites, gaps, shadowed

    def _statement(self, scope: Scope, line: int, word: str = "") -> str:
        return "; ".join(item.text for item in scope.statements if item.line == line and word in item.text.lower())

    def _read_item(self, scope: Scope, line: int, target: str) -> Element:
        for item in self._read_lists.get((scope.proc.name.lower(), line), ()):
            if field_path(item) == target and (found := element_of(item)):
                return found
        # An implied DO: some elements, not said which.
        return tuple((name, (ANY,)) for name in target.split("%"))

    # ------------------------------------------------------------- reaching

    def value(self, spot: Spot) -> Value:
        """The variable at a spot, and every definition that can reach it."""
        try:
            scope = self.pinned.scope(spot.procedure)
        except Unverifiable as problem:
            return Value(spot, Binding("unresolved", spell(spot.element)), problem=str(problem))
        root = spot.element[0][0]
        binding = self.names.resolve(scope, root)
        if binding.kind not in VARIABLES and spot.at_exit and root == scope.proc.name.lower():
            # A function's own name is its result when nothing declares it apart.
            binding = Binding(LOCAL, root, scope.proc.name.lower(), f"{scope.file}:{scope.start}")
            return self._own_result(spot, scope, binding)
        if binding.kind not in VARIABLES:
            return Value(spot, binding, problem=binding.describe())
        known, why = self.names.component(binding, [name for name, _ in spot.element[1:]])
        if known != "known":
            return Value(spot, binding, problem=f"{path_of(spot.element)}: {why}")
        found = Value(spot, binding, self.info(binding, spot.element))
        if self._constant(binding):
            text = str(found.info.get("initial", "unknown"))
            found.reaches = [Reach(Definition("parameter", scope.proc.name, 0, spot.element, expression=text,
                                              statement=found.info.get("declaration", "")), "default", link=PROVEN)]
            return found
        sites, gaps, shadowed = self._sites(scope, binding, spot.element)
        found.gaps.extend(gaps)
        if shadowed:
            found.dropped["other_variable"].append(f"{shadowed} routines set another variable of this name")
        self._reach(found, scope, sites)
        return found

    def _own_result(self, spot: Spot, scope: Scope, binding: Binding) -> Value:
        found = Value(spot, binding)
        name = path_of(spot.element)
        sites = [_Site(Definition("assign", scope.proc.name, line, element_of(row.target) or (), (), row.expression,
                                  row.item.text)) for (line, path), rows in self.updates(scope).items() if path == name
                 for row in rows]
        self._reach(found, scope, sites)
        return found

    def _reach(self, found: Value, scope: Scope, sites: list[_Site]) -> None:
        spot, binding, index = found.spot, found.binding, self.index
        here = scope.proc.name.lower()
        line = scope.end + 1 if spot.at_exit else spot.line
        status, regions, _ = ("available", [], []) if spot.at_exit else index.context_at(scope.proc.name, line)
        ordered = status == "available" and not self.irregular(scope)
        if spot.at_exit and (scope.proc.name.lower() not in index.contexts
                             or index.context_at(scope.proc.name, scope.start + 1)[0] != "available" or any(
                                 _LEAVE.search(item.text) and index.context_at(scope.proc.name, item.line)[1]
                                 for item in scope.statements)):
            # An early RETURN can skip any assignment below it.
            ordered = False
        loops = [item for item in regions if item.kind == "do"]
        inside, outside = [], []
        for site in sites:
            if _literal_conflict(site.definition.target, spot.element):
                found.dropped["other_element"].append(self._place(site))
            else:
                (inside if site.definition.procedure.lower() == here else outside).append(site)
        around = {id(site): index.context_at(scope.proc.name, site.definition.line) for site in inside}

        certain: _Site | None = None
        for site in inside:
            known, its, _ = around[id(site)]
            if ordered and known == "available" and site.whole and not site.note and site.definition.line < line \
                    and site.definition.kind == "assign" and all(region in regions for region in its) \
                    and (certain is None or site.definition.line >= certain.definition.line) \
                    and self._covers(scope, site.definition, spot, line):
                certain = site
        start = certain.definition.line if certain else 0
        certain_regions = around[id(certain)][1] if certain else []
        # A pass of these loops can come back to the read without meeting `certain`.
        open_loops = [item for item in loops if certain is None or item not in certain_regions]
        branches = _constructs(regions)

        rows: list[Reach] = []
        for site in inside:
            at, its = site.definition.line, around[id(site)][1]
            looped = any(item in open_loops for item in its)
            taken = _constructs(its)
            exclusive = ordered and any(branches.get(key, branch) != branch for key, branch in taken.items())
            if site is certain:
                rows.append(self._row(site, spot, "before", ()))
            elif at < line and not exclusive:
                if certain and at < start:
                    found.dropped["overwritten"].append(self._place(site))
                else:
                    rows.append(self._row(site, spot, "before", ("it does not always run before the read",)
                                          if ordered else ("the routine's control flow is not followed",)))
            elif looped or not ordered:
                doubts = ["it is later in the loop, so an earlier pass set it" if ordered else
                          "the routine's control flow is not followed"]
                counters = {match.group(1).lower() for item in open_loops if item in its
                            and (match := _DO_COUNTED.match(_LABEL.sub("", item.statement)))}
                used = {word for _, subs in site.definition.target for sub in subs or () for word in _WORD.findall(sub)}
                if counters & used:
                    doubts.append(f"{', '.join(sorted(counters & used))} differs between passes, so it may be "
                                  "another element")
                rows.append(self._row(site, spot, "loop", tuple(doubts)))
            elif certain:
                found.dropped["overwritten"].append(self._place(site))
            elif self._kept(scope, binding, found.info) and not spot.at_exit:
                rows.append(self._row(site, spot, "earlier_call", ("it runs after the read, so an earlier call set it",)))
            elif spot.at_exit:
                rows.append(self._row(site, spot, "before", ("it may not run before the routine ends",)))
            else:
                found.dropped["other_branch" if exclusive else "not_kept"].append(self._place(site))

        reachable: set[str] | None = None
        if certain is not None:
            reachable = set()
            for at, callee in self._calls_at.get(here, ()):
                if start < at < line or any(item.body_start <= at <= item.body_end for item in open_loops):
                    reachable |= self.closure(callee)
        for site in outside:
            if reachable is not None and site.definition.procedure.lower() not in reachable:
                found.dropped["overwritten"].append(self._place(site))
                continue
            why = ("it is in another routine, and the order of calls is not followed",) if reachable is None else (
                "it is in a routine called in between",)
            rows.append(self._row(site, spot, "input" if site.definition.kind == "input" else "other_routine", why))

        if certain is None and binding.kind == ARGUMENT:
            rows.extend(self._callers(found, scope))
        found.unset = certain is None and binding.kind != ARGUMENT and bool(rows)
        if certain is None and not rows:
            initial = found.info.get("initial")
            if initial:
                rows.append(Reach(Definition("default", scope.proc.name, 0, spot.element, expression=str(initial),
                                             statement=found.info.get("declaration", "")), "default", link=PROVEN))
            elif not found.gaps:
                found.gaps.append({"gap": "no_definition", "variable": spell(spot.element),
                                   "message": "Nothing in the facts sets it before this read, and it has no declared "
                                              "initial value."})
        entered = rows[0].how == "argument" and not rows[0].doubts if len(rows) == 1 else False
        if len(rows) == 1 and (certain is not None or entered) and not found.gaps:
            rows = [replace(rows[0], link=PROVEN, doubts=())]
        elif certain is not None:
            rows = [replace(row, doubts=("another assignment can run in between",)) if row.definition is
                    certain.definition or row.definition.key == certain.definition.key else row for row in rows]
        rows.sort(key=lambda row: (row.link != PROVEN, ORDER.index(row.how), -row.definition.line if row.how == "before"
                                   else 0, row.definition.procedure.lower(), row.definition.line))
        found.reaches = rows

    def _place(self, site: _Site) -> str:
        proc = self.index.procedure(site.definition.procedure)
        return f"{proc.path if proc else site.definition.procedure}:{site.definition.line}"

    def _row(self, site: _Site, spot: Spot, how: str, doubts: tuple[str, ...]) -> Reach:
        same = site.definition.procedure.lower() == spot.procedure.lower()
        definition = replace(site.definition, frames=spot.frames) if same else site.definition
        more = [site.note] if site.note else []
        if not site.whole and not site.note:
            more.append("it sets part of the value")
        if self._elements_unknown(definition.target, spot.element, same):
            more.append("the subscripts are not shown to be the same element")
        if definition.kind == "input" and how == "before":
            how = "input"
        elif definition.kind == "call" and how in ("before", "loop"):
            how = "call"
            more.append("the called routine may leave it as it was")
        return Reach(definition, how, (*doubts, *more))

    @staticmethod
    def _elements_unknown(target: Element, element: Element, same: bool) -> bool:
        return any((mine or theirs) and (mine != theirs or not same) and not (
            mine and theirs and all(a.isdigit() and a == b for a, b in zip(mine, theirs)))
            and mine is not None for (_, mine), (_, theirs) in zip(target, element))

    def _covers(self, scope: Scope, definition: Definition, spot: Spot, line: int) -> bool:
        """Whether an assignment sets the very element read."""
        for (_, mine), (_, theirs) in zip(definition.target, spot.element):
            if mine is None or all(item == ":" for item in mine):
                continue
            if theirs != mine or ANY in mine:
                return False
            for name in {word for item in mine for word in _WORD.findall(item)}:
                if not self._steady(scope, name, definition.line, line):
                    return False
        return True

    def _steady(self, scope: Scope, name: str, first: int, last: int) -> bool:
        """Whether a subscript variable keeps its value between two lines."""
        binding = self.names.resolve(scope, name)
        if binding.kind == UNDECLARED:
            return self.index.procedure(name) is None
        if binding.kind not in VARIABLES:
            return False
        if self._constant(binding):
            return True
        here = scope.proc.name.lower()
        between: set[str] = set()
        for at, callee in self._calls_at.get(here, ()):
            if first < at < last:
                between |= self.closure(callee)
        sites, gaps, _ = self._sites(scope, binding, ((name, None),))
        return not gaps and not any(
            (first <= site.definition.line < last) if site.definition.procedure.lower() == here
            else site.definition.procedure.lower() in between for site in sites)

    # ------------------------------------------------------------- arguments

    def _callers(self, found: Value, scope: Scope) -> list[Reach]:
        """What each caller passes: only the call the trace came through, if it did."""
        spot, name = found.spot, scope.proc.name
        dummy, suffix = spot.element[0][0], spot.element[1:]
        subscripts = spot.element[0][1]
        declared = next(item for item in scope.proc.arguments if item.name.lower() == dummy) \
            if any(item.name.lower() == dummy for item in scope.proc.arguments) else None
        if declared is None or re.search(r"\bintent\s*\(\s*out\s*\)", declared.declaration or "", re.IGNORECASE):
            return []
        frame = spot.frames[0] if spot.frames and spot.frames[0].callee.lower() == name.lower() else None
        if frame and frame.operands is not None:
            order = [item.name.lower() for item in scope.proc.arguments]
            caller = self.pinned.scope(frame.caller)
            return [Reach(Definition(
                "argument", caller.proc.name, frame.line, ((dummy, None),), suffix, frame.operands[order.index(dummy)],
                self._statement(caller, frame.line), spot.frames[1:], callee=name, dummy=dummy), "argument")]
        callers = [frame.caller] if frame else sorted({site.rpartition(":")[0] for site in scope.proc.called_at})
        rows = []
        for caller in callers:
            try:
                sites = self.calls(caller, name)
            except Unverifiable as problem:
                found.gaps.append({"gap": "caller", "procedure": caller, **problem.json()})
                continue
            for site in sites:
                for number, reference in enumerate(site.references):
                    if frame and (site.statement.line, number) != (frame.line, frame.number):
                        continue
                    passed = next((row for row in _arguments(scope.proc, reference)[0]
                                   if row["dummy"].lower() == dummy), None)
                    if passed is None:
                        found.gaps.append({"gap": "argument", "at": site.at, "message": f"{dummy} is not passed here."})
                        continue
                    actual = passed["actual"]
                    # Which element of the caller's array a dummy's element is depends on its bounds.
                    written = element_of(actual)
                    if subscripts and written:
                        actual = spell((*written[:-1], (written[-1][0], (ANY,) * len(subscripts))))
                    rows.append(Reach(Definition(
                        "argument", site.scope.proc.name, site.statement.line, ((dummy, None),), suffix,
                        actual, site.statement.text, spot.frames[1:] if frame else (), callee=name, number=number,
                        dummy=dummy), "argument", () if frame else ("one of the calls to this routine",)))
        if len(rows) == 1 and not found.gaps:
            rows = [replace(rows[0], doubts=())]
        return rows

    def enter(self, definition: Definition) -> Spot:
        """The value a called routine leaves in an argument."""
        frames = (Frame(definition.procedure, definition.line, definition.callee or "", definition.number),
                  *definition.frames)[:MAX_FRAMES]
        scope = self.pinned.scope(definition.callee or "")
        return Spot(((definition.dummy or "", None), *definition.suffix), scope.proc.name, scope.end, frames, True)

    def follow(self, read: Read, frames: Frames) -> Spot:
        """The spot a read in a statement stands for, a function's result included."""
        if read.function is None:
            return Spot(read.element, read.procedure, read.line, frames)
        scope = self.pinned.scope(read.function)
        inner = (Frame(read.procedure, read.line, read.function, read.number, read.operands), *frames)[:MAX_FRAMES]
        return Spot(((self.result_name(scope), None), *read.element), scope.proc.name, scope.end, inner, True)
