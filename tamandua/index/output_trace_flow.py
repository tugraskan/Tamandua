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
``other_element`` (different literal subscripts), ``other_branch``,
``unreachable`` (it follows a RETURN, STOP, EXIT or CYCLE in the same block), or
``not_kept`` (a local that is not saved). The one definition left is ``proven``
when it always runs before the read. Everything else is a ``candidate``.

What counts as setting a variable is decided in one place, :meth:`Flow._direct`,
for a routine's own variables, for the arguments of a routine it calls, and for
the subscripts an element is found by: assignments, READ, the answers of an I/O
statement, DO counters, calls, and writes through a pointer that may be
associated with it.

Names are settled by :mod:`tamandua.index.names`. A name it cannot settle is a
gap, not a match.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from typing import Any, Iterable

from tamandua.index.build import _under, field_path, path_prefixes
from tamandua.index.claims import CallSite, call_sites
from tamandua.index.context import ContextRegion
from tamandua.index.follow import Update, _arguments, _updates, names_in
from tamandua.index.names import _REBIND, ARGUMENT, LOCAL, MODULE_VARIABLE, UNDECLARED, Binding, _is_array
from tamandua.index.output_columns import _entity_initial
from tamandua.index.layouts import _Entity, _type_name
from tamandua.index.output_trace_terms import (
    ANY, VARIABLES, Element, Read, _action, element_of, path_of, spell, squeeze,
)
from tamandua.index.pinned import PinnedSource, Scope, Unverifiable
from tamandua.index.reads import (
    _ALLOCATE_OUTPUTS, _CONSTRUCT_NAME, _DO_COUNTED, _DO_WHILE, _IF, _INQUIRE_INPUTS, _IO, _IO_OUTPUTS, _KEYWORD,
    _LABEL, _assignment, _closing, split_top_level,
)

PROVEN, CANDIDATE = "proven", "candidate"
#: Strongest evidence first; the order definitions are listed and followed in.
ORDER = ("before", "loop", "call", "argument", "input", "default", "earlier_call", "other_routine")
#: Calls entered inside each other, before the calling routine is forgotten.
MAX_FRAMES = 6
#: Names one value is followed to through pointers, and components added on the way, as in a linked list
#: (``node => node%next``). More than that is a gap.
MAX_ALIASES, MAX_CHAIN = 1000, 3

_JUMP = re.compile(r"\bgo\s*to\b|^entry\b|^assign\b|^(?:else\s*)?if\s*\(.*\)\s*\d+\s*(?:,|$)", re.IGNORECASE)
_LEAVE = re.compile(r"(?:^|\)\s*)return\b", re.IGNORECASE)
_SAVE = re.compile(r"^save\b\s*(?:::)?\s*(.*)$", re.IGNORECASE)
_EQUIVALENCE = re.compile(r"^(?:equivalence|common)\b", re.IGNORECASE)
_RESULT = re.compile(r"\bresult\s*\(\s*([a-z_]\w*)\s*\)", re.IGNORECASE)
_WORD = re.compile(r"[a-z_]\w*")
#: A name in a subscript, with what shows it to be a component, a keyword (``dim=1``) or a function.
_USED = re.compile(r"(%|(?<!\w))([a-z_]\w*)\b(=(?!=))?(\()?")
#: Functions Fortran supplies that give the same answer for the same arguments.
_SUPPLIED = frozenset("""abs aint anint ceiling count floor iabs iachar ichar index int lbound len len_trim max max0
    maxloc maxval merge min min0 minloc minval mod modulo nint real scan shape sign size sum trim ubound
    verify""".split())
#: Statements after which the rest of their block does not run.
_STOPS = re.compile(r"^(?:return|stop|error\s*stop|exit|cycle)\b(?!\s*[=(%])", re.IGNORECASE)
_EXIT_NAMED = re.compile(r"(?:^|\)\s*)exit\s+([a-z_]\w*)\s*$", re.IGNORECASE)
_MEMORY = re.compile(r"^(allocate|deallocate)\s*(?=\()", re.IGNORECASE)
_NAMELIST = re.compile(r"/\s*([a-z_]\w*)\s*/([^/]*)", re.IGNORECASE)
_AIMED = re.compile(r"\b(?:target|pointer)\b", re.IGNORECASE)
_POINTER = re.compile(r"\bpointer\b", re.IGNORECASE)
#: ``target :: x``, apart from the declaration of ``x``.
_AIMED_LATER = re.compile(r"^(?:target|pointer)\b(?!\s*[=%(])\s*(?:::)?(.*)$", re.IGNORECASE)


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


@dataclass(frozen=True)
class _Pass:
    """A variable handed to a routine that may set it."""

    procedure: str
    file: str
    line: int
    callee: str
    row: dict[str, Any]
    #: The path handed over, what is asked for beneath the argument, and what beneath the path.
    target: str
    rest: str
    below: Element
    whole: bool


@dataclass(frozen=True)
class _Link:
    """``p => x``: one association a statement makes, with both names settled."""

    procedure: str
    line: int
    at: str
    path: str
    statement: str
    #: As written; ``None`` for ``null()``.
    target: str | None
    #: Each end as its variable and the path beneath it; ``None`` when it is not settled.
    pointer_end: tuple[Binding, str] | None
    target_end: tuple[Binding, str] | None
    #: Variables named in a target that is not settled, such as the arguments of a function.
    named: tuple[Binding, ...] = ()

    @property
    def ends(self) -> list[Binding]:
        """Every variable the statement ties to another."""
        return [] if self.target is None else [*(end[0] for end in (self.pointer_end, self.target_end) if end),
                                               *self.named]


@dataclass
class _Direct:
    """What the statements that name a variable show about it, calls not yet entered."""

    sites: list[_Site] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    shadowed: int = 0
    #: Calls it is handed to, with the note that goes with an alias.
    passes: list[tuple[_Pass, str]] = field(default_factory=list)


def _literal_conflict(one: Element, other: Element) -> bool:
    return any(mine and theirs and len(mine) == len(theirs) and any(
        a.isdigit() and b.isdigit() and int(a) != int(b) for a, b in zip(mine, theirs))
        for (_, mine), (_, theirs) in zip(one, other))


def _under_path(path: str, whole: str) -> str | None:
    """What is left of ``path`` beneath ``whole``; ``None`` when it is elsewhere."""
    if not whole:
        return path
    if path == whole:
        return ""
    return path[len(whole) + 1:] if path.startswith(f"{whole}%") else None


def _joined(*names: str) -> str:
    return "%".join(name for name in names if name)


def _bare(statement: str) -> str:
    """A statement without its label, construct name and one-line ``if``."""
    text = _CONSTRUCT_NAME.sub("", _LABEL.sub("", statement))
    guard = None if _assignment(text) else _IF.match(text)
    close = _closing(text, guard.end() - 1) if guard else None
    return text if close is None else text[close + 1:].strip()


def _listed(items: str, read: bool, repeated: bool = False) -> Iterable[tuple[str, str]]:
    """What an I/O list sets: the items of a READ, and the counter of an implied DO in any list."""
    for item in split_top_level(items):
        if item.startswith("(") and _closing(item, 0) == len(item) - 1:
            inner = split_top_level(item[1:-1])
            at = next((number for number, part in enumerate(inner) if _KEYWORD.match(part)), None)
            if at is not None:
                yield "counter", inner[at].partition("=")[0]
            yield from _listed(", ".join(inner[:at]), read, True)
        elif read:
            yield "some" if repeated else "item", item


def _io_sets(text: str, namelists: dict[str, set[str]]) -> Iterable[tuple[str, str]]:
    """``(how, variable)`` for all that a bare I/O or ALLOCATE statement sets."""
    memory = _MEMORY.match(text)
    opened = memory or _IO.match(text)
    if opened is None or _assignment(text):
        return
    word, rest = opened.group(1).lower(), text[opened.end():].strip()
    control, items = "", rest
    if rest.startswith("("):
        close = _closing(rest, 0)
        if close is None:
            return
        control, items = rest[1:close], rest[close + 1:].strip()
    elif word in ("read", "print"):
        # `read *, a`: the format comes first, unbracketed.
        items = ", ".join(split_top_level(rest)[1:])
    else:
        control, items = rest, ""
    specs = []
    for number, spec in enumerate(split_top_level(control)):
        keyword = _KEYWORD.match(spec)
        specs.append((keyword.group(1).lower() if keyword else None, number, spec[keyword.end():] if keyword else spec))
    outputs = _ALLOCATE_OUTPUTS if memory else _IO_OUTPUTS | ({"id"} if word in ("read", "write") else set())
    for name, number, value in specs:
        if name in outputs or (word == "inquire" and name and name not in _INQUIRE_INPUTS):
            yield "answer", value
        elif word == "write" and (name == "unit" or (name is None and number == 0)):
            yield "internal", value
        elif word == "read" and (name == "nml" or (name is None and number == 1)):
            for member in sorted(namelists.get(value.strip().lower(), ())):
                yield "some", member
        elif memory and name is None and any(other == "source" for other, _, _ in specs):
            # The brackets hold bounds, not a subscript.
            yield "some", value
    if word in ("read", "write", "print"):
        yield from _listed(items, word == "read")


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


class SourceTables:
    """What one source tree says, whatever is asked of it: calls, pointers, I/O answers, jumps and declarations.

    Reading these takes most of the time of a trace. They follow from the
    source and its facts alone, so they are read once for each
    :class:`PinnedSource`, which holds one tree and one index and is never
    changed. What depends on the question stays in :class:`Flow`.
    """

    def __init__(self, pinned: PinnedSource):
        self.pinned, self.index, self.names = pinned, pinned.index, pinned.names
        self._by_path: dict[str, dict[tuple[int, str], list[Update]]] = {}
        self._dead_found: dict[str, list[tuple[int, int]]] = {}
        self._closures: dict[str, frozenset[str]] = {}
        self._calls_found: dict[tuple[str, str], list[CallSite] | dict[str, str]] = {}
        self._jumps: dict[str, bool] = {}

    @classmethod
    def of(cls, pinned: PinnedSource) -> "SourceTables":
        if cls not in pinned.shared:
            pinned.shared[cls] = cls(pinned)
        return pinned.shared[cls]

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
    def _passed(self) -> dict[str, list[tuple[str, int, str]]]:
        """Paths passed to a routine: path -> ``(procedure, line, callee)``."""
        found: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for path, reads in self.index.reads.items():
            for read in reads:
                if read.kind in ("call_argument", "function_argument") and read.detail:
                    found[path].append((read.procedure, read.line, read.detail))
        return found

    @cached_property
    def _scopes(self) -> list[Scope]:
        found = []
        for proc in self.index.procedures.values():
            try:
                found.append(self.pinned.scope(proc.name))
            except Unverifiable:
                continue
        return found

    @cached_property
    def _namelists(self) -> dict[str, set[str]]:
        found: dict[str, set[str]] = defaultdict(set)
        for file, text in self.pinned._folded.items():
            for item in self.pinned.statements(file) if "namelist" in text else ():
                if item.text.lower().startswith("namelist"):
                    for group, members in _NAMELIST.findall(item.text):
                        found[group.lower()].update(_WORD.findall(members.lower()))
        return found

    @cached_property
    def _answers(self) -> dict[str, list[tuple[str, int, Element, str, str]]]:
        """Variables an I/O or ALLOCATE statement sets, beyond the READ items the facts list."""
        listed = {(site, path) for path, rows in self.index._writer_paths().reads.items() for _, site, _, _ in rows}
        found: dict[str, list[tuple[str, int, Element, str, str]]] = defaultdict(list)
        for scope in self._scopes:
            for item in scope.statements:
                for how, name in _io_sets(_bare(item.text), self._namelists):
                    element = element_of(name)
                    if element is None:
                        # Something like `text(1:2)(3:4)`: some of the variable it starts with.
                        word = _WORD.match(name.strip().lower())
                        element = ((word.group(), (ANY,)),) if word else None
                    elif how == "some":
                        element = tuple((part, subs and (ANY,) * len(subs)) for part, subs in element)
                    if element and not (how in ("item", "some")
                                        and (f"{scope.proc.name}:{item.line}", path_of(element)) in listed):
                        found[path_of(element)].append((scope.proc.name, item.line, element, item.text, how))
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
        for scope in self._scopes:
            for item in scope.statements:
                if counted := _DO_COUNTED.match(_CONSTRUCT_NAME.sub("", _LABEL.sub("", item.text))):
                    found[counted.group(1).lower()].append((scope.proc.name, item.line, item.text))
        return found

    # ------------------------------------------------------------- pointers

    @cached_property
    def _links(self) -> list[_Link]:
        """Every pointer association, behind a one-line ``if`` or in a declaration too, and every ASSOCIATE name."""
        found: list[_Link] = []

        def settled(resolve: Any, text: str) -> tuple[Binding, str] | None:
            element = element_of(text)
            binding = resolve(element[0][0]) if element else None
            return (binding, path_of(element[1:])) if binding and binding.kind in VARIABLES else None

        def add(resolve: Any, procedure: str, line: int, file: str, pointer: str, target: str, statement: str) -> None:
            null = squeeze(target).startswith("null(")
            end = None if null else settled(resolve, target)
            named = () if null or end else tuple(binding for name in sorted(set(_WORD.findall(target.lower())))
                                                 if (binding := resolve(name)).kind in VARIABLES)
            found.append(_Link(procedure, line, f"{file}:{line}", field_path(pointer) or pointer.lower(), statement,
                               None if null else target, settled(resolve, pointer), end, named))

        for scope in self._scopes:
            if "=>" not in self.pinned.files[scope.file]:
                continue
            resolve = partial(self.names.resolve, scope)
            for item in scope.statements:
                if "=>" not in item.text:
                    continue
                if rebound := _REBIND.match(_LABEL.sub("", item.text)):
                    for part in split_top_level(rebound.group(1)):
                        name, arrow, target = part.partition("=>")
                        # An expression that is not a variable cannot be set through its name.
                        if arrow and element_of(target):
                            add(resolve, scope.proc.name, item.line, scope.file, name.strip(), target.strip(),
                                item.text)
                elif (made := _action(item.text)) and made[1] == "=>":
                    add(resolve, scope.proc.name, item.line, scope.file, made[0], made[2], item.text)
            for local in scope.proc.locals:
                if (local.initial or "").startswith(">"):
                    add(resolve, scope.proc.name, scope.start, scope.file, local.name, local.initial[1:].strip(),
                        local.declaration or "")
        for (module, name), item in self.index.module_variables.items():
            if (item.initial or "").startswith(">"):
                resolve = partial(self.names.module_variable, module)
                file, _, line = (resolve(name).at or f"{module}:0").rpartition(":")
                add(resolve, "", int(line), file, name, item.initial[1:].strip(), item.declaration or "")
        return found

    @cached_property
    def _linked_at(self) -> dict[tuple[str, int, str], _Link]:
        return {(link.procedure.lower(), link.line, link.path): link for link in self._links}

    @cached_property
    def _aimed_later(self) -> set[str]:
        """Names given TARGET or POINTER by a statement of its own, in any routine or module."""
        return {name for file, text in self.pinned._folded.items() if "target" in text or "pointer" in text
                for item in self.pinned.statements(file) if (match := _AIMED_LATER.match(item.text))
                for name in _WORD.findall(match.group(1).lower())}

    def _aimable(self, binding: Binding, rest: str) -> bool:
        """Whether a pointer can be associated with a variable: only a TARGET or a POINTER can have one."""
        if binding.name in self._aimed_later:
            return True
        names = tuple((name, None) for name in rest.split("%") if name)
        return any(_AIMED.search(self.info(binding, ((binding.name, None), *names[:count])).get("declaration", "")
                                 .partition("::")[0]) for count in range(len(names) + 1))

    @cached_property
    def _linking(self) -> set[tuple[str, str]]:
        """Arguments a routine, or one it calls, associates a pointer with."""
        found = {((end.owner or "").lower(), end.name) for link in self._links for end in link.ends
                 if end.kind == ARGUMENT}
        grown = bool(found)
        while grown:
            grown = False
            for path, rows in self._passed.items():
                for procedure, line, callee in rows:
                    key = procedure.lower(), path.partition("%")[0]
                    if key not in found and any(name == callee.lower() for name, _ in found) \
                            and any(item.name.lower() == key[1] for item in getattr(
                                self.index.procedure(procedure), "arguments", ())) \
                            and any((callee.lower(), row["dummy"].lower()) in found
                                    for row, _ in self._routes(procedure, line, callee, path)[0]):
                        found.add(key)
                        grown = True
        return found

    def _aliases(self, binding: Binding, rest: str) -> tuple[list[tuple[Binding, str, str]], list[dict[str, Any]]]:
        """Other names that may stand for the same storage, each with the association that says so.

        A pointer may hold what any of its targets hold, so those are found
        first; then every pointer that can have been associated with one of
        them. The order of the associations is not followed.
        """
        gaps: list[dict[str, Any]] = []
        if not self._links:
            return [], gaps
        start = binding, rest, ""
        seen = {(binding.key, rest)}
        found = [start]
        longest = MAX_CHAIN + max([rest.count("%"), *(end[1].count("%") for link in self._links
                                                      for end in (link.pointer_end, link.target_end) if end)])

        def gap(at: str, message: str) -> None:
            gaps.append({"gap": "pointer", "at": at, "message": message})

        def spread(back: bool) -> None:
            for here, now, _ in found:
                for link in self._links:
                    mine, other = (link.pointer_end, link.target_end) if back else (link.target_end, link.pointer_end)
                    if link.target is None or mine is None or mine[0].key != here.key:
                        continue
                    below = _under_path(now, mine[1])
                    if below is None and (back or _under_path(mine[1], now) is None):
                        continue
                    if other is None:
                        gap(link.at, f"`{link.statement}` ties {_joined(here.name, now)} to something that is not "
                                     "settled, and what is set through it is not followed.")
                        continue
                    one = other[0], _joined(other[1], below or "")
                    if (one[0].key, one[1]) in seen:
                        continue
                    if len(found) >= MAX_ALIASES:
                        gap(link.at, f"Pointers tie {_joined(binding.name, rest)} to more than {MAX_ALIASES} names.")
                        return
                    if one[1].count("%") > longest:
                        gap(link.at, f"`{link.statement}` leads from one record to the next, and "
                                     f"{_joined(binding.name, rest)} is followed through {MAX_CHAIN} of them.")
                        continue
                    seen.add((one[0].key, one[1]))
                    if one[0].kind == ARGUMENT and one[0].key != binding.key:
                        gap(link.at, f"{one[0].name} is an argument of {one[0].owner}, and what a caller sets through "
                                     "the variable it passes there is not followed.")
                    found.append((*one, f"written as {_joined(one[0].name, one[1])}, which pointer {link.path} "
                                        f"({link.at}) may point to" if back else
                                  f"written through pointer {link.path} ({link.at}), which may point elsewhere"))

        spread(True)
        spread(False)
        if self._aimable(binding, rest):
            for link in self._links:
                # A function can hand back a pointer to what it is given, or to a module variable.
                if link.target is not None and link.target_end is None and link.pointer_end is not None and (
                        binding.kind == MODULE_VARIABLE or binding.key in {item.key for item in link.named}):
                    gap(link.at, f"`{link.statement}`: what the pointer is associated with is not settled, and "
                                 f"{_joined(binding.name, rest)} can be the target of a pointer.")
            if binding.kind == ARGUMENT:
                gaps.extend(self._passed_target(binding))
        return found[1:], gaps

    def _passed_target(self, binding: Binding) -> list[dict[str, Any]]:
        """A dummy that is a TARGET or POINTER can be reached through what its caller associated."""
        proc = self.index.procedure(binding.owner or "")
        tied = {end.key for link in self._links for end in link.ends}
        found = []
        for caller in sorted({site.rpartition(":")[0] for site in (proc.called_at if proc else ())}):
            try:
                sites = self.calls(caller, proc.name)
            except Unverifiable:
                continue
            for site in sites:
                for row in (row for reference in site.references for row in _arguments(proc, reference)[0]):
                    actual = element_of(row["actual"]) if row["dummy"].lower() == binding.name else None
                    if actual and self.names.resolve(site.scope, actual[0][0]).key in tied:
                        found.append({"gap": "pointer", "at": site.at, "message": f"{row['actual']} is passed as "
                                      f"{binding.name} here and is also tied to a pointer, which can change it."})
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
            self._calls_found[key] = found.refusal or found.sites
        known = self._calls_found[key]
        if isinstance(known, dict):
            raise Unverifiable(known["reason"], known["message"])
        return known

    def irregular(self, scope: Scope) -> bool:
        """Whether a routine can jump, so that line order proves nothing."""
        name = scope.proc.name.lower()
        if name not in self._jumps:
            named = {match.group(1).lower() for item in scope.statements if (match := _EXIT_NAMED.search(item.text))}
            # EXIT can leave a named BLOCK or IF as well as a loop, and that is a jump.
            loops = {item.text.partition(":")[0].strip().lower() for item in scope.statements
                     if re.match(r"^(?:\d+\s+)?\w+\s*:\s*do\b", item.text, re.IGNORECASE)}
            self._jumps[name] = bool(named - loops) or any(
                _JUMP.search(_LABEL.sub("", item.text)) or _EQUIVALENCE.match(item.text) for item in scope.statements)
        return self._jumps[name]

    def _dead(self, scope: Scope) -> list[tuple[int, int]]:
        """Lines that never run: the rest of a block after an unconditional RETURN, STOP, EXIT or CYCLE."""
        name = scope.proc.name.lower()
        if name not in self._dead_found:
            found = []
            for item in scope.statements if not self.irregular(scope) else ():
                if _STOPS.match(_LABEL.sub("", item.text)):
                    status, regions, _ = self.index.context_at(scope.proc.name, item.line)
                    if status in ("available", "partial"):
                        found.append((item.line + 1, min((region.body_end for region in regions), default=scope.end)))
            self._dead_found[name] = found
        return self._dead_found[name]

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

    def _routes(self, caller: str, line: int, callee: str, path: str) -> tuple[list[tuple[dict[str, Any], str]], str]:
        """Each argument of a call that carries ``path``, what is left beneath the dummy, and any trouble."""
        proc = self.index.procedure(callee)
        rows: list[tuple[dict[str, Any], str]] = []
        try:
            sites = [site for site in self.calls(caller, callee) if site.statement.line == line]
        except Unverifiable as problem:
            return [], str(problem)
        if not sites or proc is None:
            return [], "the call was not found in the statement"
        trouble = ""
        for site in sites:
            for number, reference in enumerate(site.references):
                read, problems = _arguments(proc, reference)
                trouble = trouble or "; ".join(problems)
                for row in read:
                    actual = field_path(row["actual"])
                    if actual and (path == actual or path.startswith(f"{actual}%")):
                        rows.append(({**row, "number": number, "statement": site.statement.text},
                                     path[len(actual) + 1:]))
        return rows, trouble


class Flow:
    """The answers to one question. ``work`` counts the names it had to settle."""

    def __init__(self, pinned: PinnedSource):
        self.pinned, self.index, self.names = pinned, pinned.index, pinned.names
        self.tables = SourceTables.of(pinned)
        self._sites_found: dict[tuple, tuple[list[_Site], list[dict[str, Any]], int]] = {}
        self._direct_found: dict[tuple, _Direct] = {}
        self._arguments_set: dict[tuple[str, str, str], tuple[bool, list[_Pass], list[dict[str, Any]]]] = {}
        self._outcomes: dict[tuple[str, str, str], tuple[bool, list[dict[str, Any]]]] = {}
        self.work = 0

    # -------------------------------------------------------------- writers

    def may_write(self, callee: str, dummy: str, below: str) -> tuple[bool, list[dict[str, Any]]]:
        """Whether a routine can change an argument, or a component ``below`` it, and what was not settled."""
        key = callee.lower(), dummy.lower(), below
        if key not in self._outcomes:
            seen, waiting, gaps = {key}, [key], []
            writes = False
            while waiting and not writes:
                writes, passes, missing = self._argument_set(*waiting.pop())
                gaps.extend(missing)
                for item in passes:
                    inner = item.callee.lower(), item.row["dummy"].lower(), item.rest
                    if inner not in seen:
                        seen.add(inner)
                        waiting.append(inner)
            self._outcomes[key] = writes, [] if writes else gaps
        return self._outcomes[key]

    def _argument_set(self, callee: str, dummy: str, below: str) -> tuple[bool, list[_Pass], list[dict[str, Any]]]:
        """Whether a routine sets an argument itself, and the calls it hands it on to."""
        key = callee, dummy, below
        if key not in self._arguments_set:
            self._arguments_set[key] = self._read_argument(*key)
        return self._arguments_set[key]

    def _read_argument(self, callee: str, dummy: str, below: str) -> tuple[bool, list[_Pass], list[dict[str, Any]]]:
        proc = self.index.procedure(callee)
        item = next((entry for entry in (proc.arguments if proc else ()) if entry.name.lower() == dummy), None)
        if item is None:
            return False, [], []
        gaps: list[dict[str, Any]] = []
        scope = self._scope(callee, gaps)
        binding = self.names.resolve(scope, dummy) if scope else None
        if scope is None or binding is None or binding.kind != ARGUMENT:
            return False, [], gaps or [{"gap": "unsettled_name", "procedure": callee, "variable": dummy,
                                        "message": f"What {dummy} is in {callee} is not settled."}]
        attributes = (item.declaration or "").partition("::")[0]
        if re.search(r"\bintent\s*\(\s*out\s*\)", attributes, re.IGNORECASE):
            # What it held is gone when the routine starts, whether or not the routine sets it.
            return True, [], []
        names = tuple((name, None) for name in below.split("%") if name)
        # INTENT(IN) protects a pointer, not what it points to.
        points = _POINTER.search(attributes) or dummy in self.tables._aimed_later or any(_POINTER.search(
            self.tables.info(binding, ((dummy, None), *names[:count])).get("declaration", ""))
            for count in range(1, len(names) + 1))
        if re.search(r"\bvalue\b", attributes, re.IGNORECASE) or (
                not points and re.search(r"\bintent\s*\(\s*in\s*\)", attributes, re.IGNORECASE)):
            return False, [], []
        direct = self._direct(binding, _joined(dummy, below))
        return bool(direct.sites), [item for item, _ in direct.passes], direct.gaps

    def _direct(self, binding: Binding, path: str) -> _Direct:
        """Every statement in the tree that names this variable, or an alias of it, to set it or hand it on."""
        key = binding.key, path
        if key in self._direct_found:
            return self._direct_found[key]
        rest = path.partition("%")[2]
        found = _Direct()
        roots = self.names.import_spellings(binding.name) if binding.kind == MODULE_VARIABLE else [binding.name]
        for root in roots:
            self._spelled(binding, _joined(root, rest), "", found)
        aliases, gaps = self.tables._aliases(binding, rest)
        found.gaps.extend(gaps)
        for other, beneath, note in aliases:
            spellings = self.names.import_spellings(other.name) if other.kind == MODULE_VARIABLE else [other.name]
            for root in spellings:
                aside = _Direct()
                self._spelled(other, _joined(root, beneath), note, aside)
                # Aiming a pointer elsewhere does not change what it was aimed at.
                found.sites.extend(site for site in aside.sites if site.definition.kind != "pointer")
                found.gaps.extend(aside.gaps)
                found.passes.extend(aside.passes)
        self._direct_found[key] = found
        return found

    def _sites(self, scope: Scope, binding: Binding, element: Element) -> tuple[list[_Site], list[dict[str, Any]], int]:
        """Every statement in the tree that sets this variable, wherever it is.

        The third value counts statements that set *another* variable spelled
        the same, so what was told apart is not hidden.
        """
        path = path_of(element)
        key = binding.key, path
        if key in self._sites_found:
            return self._sites_found[key]
        direct = self._direct(binding, path)
        sites, gaps = list(direct.sites), list(direct.gaps)
        for item, note in direct.passes:
            writes, missing = self.may_write(item.callee, item.row["dummy"], item.rest)
            if writes:
                sites.append(_Site(Definition(
                    "call", item.procedure, item.line, element_of(item.row["actual"]) or (), item.below,
                    statement=item.row["statement"], callee=self.index.procedure(item.callee).name,
                    number=item.row["number"], dummy=item.row["dummy"].lower()), item.whole and not note, note))
            elif missing:
                gaps.append({"gap": "call", "at": f"{item.file}:{item.line}", "message": f"{item.target} is passed to "
                             f"{item.callee}, and whether it is set there is not settled.", "inside": missing[:5]})
        unique: dict[tuple, _Site] = {}
        for site in sites:
            unique.setdefault(site.definition.key, site)
        self._sites_found[key] = list(unique.values()), gaps, direct.shadowed
        return self._sites_found[key]

    def _scope(self, procedure: str, gaps: list[dict[str, Any]]) -> Scope | None:
        try:
            return self.pinned.scope(procedure)
        except Unverifiable as problem:
            gaps.append({"gap": "routine", "procedure": procedure, **problem.json()})
            return None

    def _spelled(self, binding: Binding, path: str, note: str, out: _Direct) -> None:
        """Add to ``out`` what is done to a variable under one spelling. ``note`` is set for an alias."""
        index, root = self.index, path.partition("%")[0]
        paths = index._writer_paths()
        related = [*path_prefixes(path), *_under(paths.writer_keys, path)]
        gaps, sites = out.gaps, out.sites
        verdicts: dict[str, Scope | None] = {}
        # Only the routines of one file can see a local of one of them.
        home = None if binding.kind == MODULE_VARIABLE else index.procedure(binding.owner or "")

        def owner(procedure: str) -> Scope | None:
            """The routine, when ``root`` is this variable there."""
            name = procedure.lower()
            if home is not None and getattr(index.procedure(name), "path", None) != home.path:
                return None
            if name not in verdicts:
                self.work += 1
                verdicts[name] = None
                scope = self._scope(procedure, gaps)
                found = self.names.resolve(scope, root) if scope else None
                if scope and found and (found.key == binding.key or self._is_result(scope, binding, found)):
                    verdicts[name] = scope
                elif scope and found and found.kind not in (*VARIABLES, UNDECLARED):
                    gaps.append({"gap": "unsettled_name", "procedure": scope.proc.name, "variable": path,
                                 "message": f"{root} is set in {scope.proc.name}, and whether it is this variable is "
                                            f"not settled: {found.describe()}"})
                elif scope:
                    out.shadowed += 1
            return verdicts[name]

        def below(target: str) -> Element:
            return tuple((name, None) for name in path[len(target) + 1:].split("%") if name)

        def below_root(target: str) -> Element:
            return tuple((name, None) for name in target.split("%")[1:])

        for target in related:
            for site in dict.fromkeys(index.writers.get(target, ())):
                procedure, _, text = site.rpartition(":")
                scope = owner(procedure)
                if scope is None:
                    continue
                line, partial = int(text), len(target) > len(path)
                rows = self.tables.updates(scope).get((line, target), [])
                for row in rows:
                    written = element_of(row.target)
                    if written is not None:
                        sites.append(_Site(Definition("assign", scope.proc.name, line, written, below(target),
                                                      row.expression, row.item.text), not partial and not note, note))
                if rows:
                    continue
                pointed = self.tables._linked_at.get((scope.proc.name.lower(), line, target))
                if pointed:
                    written = element_of(target) or ()
                    sites.append(_Site(Definition("pointer", scope.proc.name, line, written, below(target),
                                                  pointed.target or "null()", pointed.statement),
                                       not partial and not note, note))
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
                        statement=self._statement(scope, int(text), "read")), len(target) <= len(path) and not note,
                        note))
            for procedure, line, written, statement, how in self.tables._answers.get(target, ()):
                if (scope := owner(procedure)) is None:
                    continue
                vartype = self.tables.info(binding, ((root, None), *below_root(target))).get("type", "character")
                if how == "internal" and not vartype.lower().startswith("character"):
                    continue  # `write (unit, ...)`: a unit number is read
                sites.append(_Site(Definition("io_answer", scope.proc.name, line, written, below(target),
                                              statement=statement), len(target) <= len(path) and not note, note))
            for procedure, line, callee in self.tables._passed.get(target, ()):
                if (scope := owner(procedure)) is None:
                    continue
                at = f"{scope.file}:{line}"
                if index.procedure(callee) is None:
                    gaps.append({"gap": "outside_routine", "at": at, "message":
                                 f"{target} is passed to {callee}, which is not in the facts and could set it."})
                    continue
                # A component handed over can change part of the record asked for.
                partial_ = len(target) > len(path)
                routes, trouble = self.tables._routes(procedure, line, callee, target if partial_ else path)
                if trouble:
                    gaps.append({"gap": "call", "at": at, "message": f"{target} is passed to {callee}, and the "
                                 f"arguments were not all read: {trouble}."})
                for row, rest in routes:
                    if field_path(row["actual"]) != target:
                        continue
                    if (callee.lower(), row["dummy"].lower()) in self.tables._linking and self.tables._aimable(
                            binding, target.partition("%")[2]):
                        gaps.append({"gap": "pointer", "at": at, "message": f"{target} is passed to {callee}, which "
                                     "associates a pointer with it, and what is set through that is not followed."})
                    out.passes.append((_Pass(scope.proc.name, scope.file, line, callee, row, target, rest,
                                             below(target), not partial_), note))
        if "%" not in path:
            for procedure, line, header in self.tables._loops.get(root, ()):
                if (scope := owner(procedure)) is not None:
                    sites.append(_Site(Definition("loop_index", scope.proc.name, line, ((root, None),),
                                                  expression=header, statement=header), not note, note))

    @staticmethod
    def _is_result(scope: Scope, binding: Binding, found: Binding) -> bool:
        """A function's own name, asked about as its result: see :meth:`value`."""
        name = scope.proc.name.lower()
        return found.kind not in VARIABLES and binding.kind == LOCAL and binding.name == binding.owner == name

    def _statement(self, scope: Scope, line: int, word: str = "") -> str:
        return "; ".join(item.text for item in scope.statements if item.line == line and word in item.text.lower())

    def _read_item(self, scope: Scope, line: int, target: str) -> Element:
        for item in self.tables._read_lists.get((scope.proc.name.lower(), line), ()):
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
            found = Value(spot, binding)
            sites, gaps, _ = self._sites(scope, binding, spot.element)
            found.gaps.extend(gaps)
            self._reach(found, scope, sites)
            return found
        if binding.kind not in VARIABLES:
            return Value(spot, binding, problem=binding.describe())
        known, why = self.names.component(binding, [name for name, _ in spot.element[1:]])
        if known != "known":
            return Value(spot, binding, problem=f"{path_of(spot.element)}: {why}")
        found = Value(spot, binding, self.tables.info(binding, spot.element))
        if self.tables._constant(binding):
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

    def _reach(self, found: Value, scope: Scope, sites: list[_Site]) -> None:
        spot, binding, index = found.spot, found.binding, self.index
        here = scope.proc.name.lower()
        line = spot.line
        dead = self.tables._dead(scope)
        if spot.at_exit:
            # The routine ends at its first unconditional RETURN, or at its last line.
            line = min((first for first, last in dead if last == scope.end), default=scope.end + 1)
        status, regions, _ = ("available", [], []) if spot.at_exit else index.context_at(scope.proc.name, line)
        ordered = status == "available" and not self.tables.irregular(scope)
        if not spot.at_exit:
            dead = [span for span in dead if not span[0] <= line <= span[1]]
        if spot.at_exit and (scope.proc.name.lower() not in index.contexts
                             or index.context_at(scope.proc.name, scope.start + 1)[0] != "available" or any(
                                 _LEAVE.search(item.text) and item.line < line - 1
                                 and not any(first <= item.line <= last for first, last in dead)
                                 for item in scope.statements)):
            # An early RETURN can skip any assignment below it.
            ordered = False
        loops = [item for item in regions if item.kind == "do"]
        if not spot.at_exit and any(item.line == line and _DO_WHILE.match(_bare(item.text))
                                    for item in scope.statements):
            # The test of a DO WHILE is read again after every pass.
            loops += [item for item in index.contexts[here].regions if item.kind == "do" and item.line == line]
        inside, outside = [], []
        for site in sites:
            if self._other_element(site, spot):
                found.dropped["other_element"].append(self._place(site))
            elif site.definition.procedure.lower() != here:
                outside.append(site)
            elif any(first <= site.definition.line <= last for first, last in dead):
                found.dropped["unreachable"].append(self._place(site))
            else:
                inside.append(site)
        if any(site.definition.line == line for site in inside) and self._crowded(scope, line):
            ordered = False
        around = {id(site): index.context_at(scope.proc.name, site.definition.line) for site in inside}

        certain: _Site | None = None
        for site in inside:
            known, its, _ = around[id(site)]
            if ordered and known == "available" and site.whole and not site.note and site.definition.line < line \
                    and site.definition.kind == "assign" and all(region in regions for region in its) \
                    and (certain is None or site.definition.line >= certain.definition.line) \
                    and not self._shared_line(scope, site, inside) \
                    and self._covers(scope, site.definition, spot, line, [item for item in loops if item not in its]):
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
            elif self.tables._kept(scope, binding, found.info) and not spot.at_exit:
                rows.append(self._row(site, spot, "earlier_call", ("it runs after the read, so an earlier call set it",)))
            elif spot.at_exit:
                rows.append(self._row(site, spot, "before", ("it may not run before the routine ends",)))
            else:
                found.dropped["other_branch" if exclusive else "not_kept"].append(self._place(site))

        reachable: set[str] | None = None
        if certain is not None:
            reachable = set()
            for at, callee in self.tables._calls_at.get(here, ()):
                if start < at < line or any(item.line <= at <= item.body_end for item in open_loops):
                    reachable |= self.tables.closure(callee)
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
                                             statement=found.info.get("declaration", "")), "default",
                                  *((("something that was not settled may set it",),) if found.gaps else ((), PROVEN))))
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

    def _other_element(self, site: _Site, spot: Spot) -> bool:
        """Whether literal subscripts show that a statement sets another element."""
        made = site.definition
        if site.note or not _literal_conflict(made.target, spot.element):
            return False  # a pointer can number the same elements differently
        proc = self.index.procedure(made.callee or "") if made.kind == "call" else None
        # `call fill (a(1))` hands an array argument all that follows a(1).
        return not any(item.name.lower() == made.dummy and (_is_array(item.name, item.declaration) or re.search(
            r"\bdimension\b", item.vartype or "", re.IGNORECASE)) for item in (proc.arguments if proc else ()))

    @staticmethod
    def _crowded(scope: Scope, line: int) -> bool:
        return sum(item.line == line for item in scope.statements) > 1

    def _shared_line(self, scope: Scope, site: _Site, others: list[_Site]) -> bool:
        """Whether another statement on the same line can undo or skip this one."""
        line = site.definition.line
        return self._crowded(scope, line) and (
            any(other is not site and other.definition.line == line for other in others)
            or any(item.line == line and re.search(r"\b(?:return|exit|cycle)\b", item.text, re.IGNORECASE)
                   for item in scope.statements))

    def _covers(self, scope: Scope, definition: Definition, spot: Spot, line: int,
                repeats: list[ContextRegion]) -> bool:
        """Whether an assignment sets the very element read, on every pass of the loops that repeat only the read."""
        for (_, mine), (_, theirs) in zip(definition.target, spot.element):
            if mine is None or all(item == ":" for item in mine):
                continue
            if theirs != mine or ANY in mine:
                return False
            for component, name, keyword, called in {found for item in mine for found in _USED.findall(item)}:
                if self.names.resolve(scope, name).kind == UNDECLARED and self.index.procedure(name) is None:
                    # Nothing declares it. The facts do not record what sets an implicitly typed variable, and a
                    # function that is not in them can answer differently each time.
                    if not (component or keyword or (called and name in _SUPPLIED)):
                        return False
                elif not self._steady(scope, name, definition.line, line, repeats):
                    return False
        return True

    def _steady(self, scope: Scope, name: str, first: int, last: int, repeats: list[ContextRegion]) -> bool:
        """Whether a subscript variable keeps its value from one line to another, however often the second runs."""
        binding = self.names.resolve(scope, name)
        if binding.kind not in VARIABLES:
            return False
        if self.tables._constant(binding):
            return True

        def between(at: int) -> bool:
            # A pass after the first comes round through the whole loop, so what follows the read counts too.
            return first <= at < last or any(item.line <= at <= item.body_end for item in repeats)

        here = scope.proc.name.lower()
        called: set[str] = set()
        for at, callee in self.tables._calls_at.get(here, ()):
            if between(at):
                called |= self.tables.closure(callee)
        sites, gaps, _ = self._sites(scope, binding, ((name, None),))
        return not gaps and not any(
            between(site.definition.line) if site.definition.procedure.lower() == here
            else site.definition.procedure.lower() in called for site in sites) \
            and not (self._crowded(scope, last) and any(site.definition.line == last for site in sites))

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
                sites = self.tables.calls(caller, name)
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
        return Spot(((self.tables.result_name(scope), None), *read.element), scope.proc.name, scope.end, inner, True)
