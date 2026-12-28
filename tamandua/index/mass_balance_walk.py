"""Walk the calls below one routine and give every value one name along the way.

``soil1(j)%mn(l)%no3`` in one routine and ``pool`` in another can be the same
number. Matching spellings cannot show that, and it also joins two locals that
only share a name. So each *visit* (one call site reached one way) rewrites the
names it uses into names that mean the same thing everywhere in the walk:

=====================  ======================================================
``module::name``       a module variable, whatever an import calls it
``name#v3``            a local of visit 3
``name@do69#v3``       a local loop index, inside the loop that starts at 69
the actual argument    a dummy, replaced by what its call passed
``?name#v3``           not settled by the source; never matched elsewhere
=====================  ======================================================

A local that is set once, unconditionally, to another plain variable
(``j = ihru``) is replaced by that variable.

:class:`Walk` is bounded in depth, calls per visit, visits and statements read.
Every call it does not follow is counted, and every limit it hits is a gap.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Collection, Iterable, Iterator

from tamandua.index.build import field_path, read_targets
from tamandua.index.claims import Reference, call_sites, references
from tamandua.index.compare import spelled
from tamandua.index.context import ContextRegion
from tamandua.index.follow import _EXTREMA, Update, _arguments, _relation, _updates, names_in
from tamandua.index.names import ARGUMENT, LOCAL, MODULE_VARIABLE, PROCEDURE, UNRESOLVED
from tamandua.index.pinned import PinnedSource, Scope, Unverifiable
from tamandua.index.reads import (
    _CALL, _DOT_WORD, _IF, _KEYWORD, _LABEL, _NAME, _NUMBER, LogicalStatement, _closing, _skip_literal, _skip_space,
    split_top_level,
)

#: ``(ordinal, 1)`` for a statement and ``(ordinal, 0, call, *inner)`` for what a
#: call in it does, so plain tuple order is the order the text is written in.
Order = tuple[int, ...]

_DO_INDEX = re.compile(r"do\s+(?:\d+\s*,?\s*)?([a-z_]\w*)\s*=", re.IGNORECASE)
_LEAVE = re.compile(r"^(return|stop|error\s+stop|cycle|exit)\b\s*([a-z_]\w*)?", re.IGNORECASE)
_JUMP = re.compile(r"^(?:go\s*to|entry|associate|equivalence|common)\b", re.IGNORECASE)
_LITERAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[edq][+-]?\d+)?(?:_\w+)?\Z", re.IGNORECASE)
_CANONICAL = re.compile(r"\??[a-z_]\w*(?:::[a-z_]\w*)?(?:@do\d+)?(?:#v\d+)?")


@dataclass(frozen=True)
class Bounds:
    """How far to look. Reaching one is reported, never silent."""

    depth: int = 8
    fanout: int = 60
    visits: int = 200
    work: int = 200_000

    def __post_init__(self) -> None:
        for name, most in (("depth", 50), ("fanout", 1000), ("visits", 5000), ("work", 5_000_000)):
            value = getattr(self, name)
            if type(value) is not int or not (0 if name == "depth" else 1) <= value <= most:
                raise ValueError(f"{name} must be a whole number up to {most}")


# ---------------------------------------------------------- canonical names

def parse(text: str) -> tuple[str, tuple[str, ...]] | None:
    """The path and the subscripts of a canonical reference; ``None`` for an expression."""
    match = _CANONICAL.match(text)
    if match is None:
        return None
    path, subscripts, position = match.group(), [], match.end()
    while position < len(text):
        if text[position] == "(":
            close = _closing(text, position)
            if close is None:
                return None
            subscripts.append(f"{path.count('%')}:{text[position + 1:close]}")
            position = close + 1
        elif text[position] == "%" and (part := _NAME.match(text, position + 1)):
            path += f"%{part.group()}"
            position = part.end()
        else:
            return None
    return (path, tuple(subscripts)) if "::" in path or "#" in path else None


def paths_in(text: str) -> set[str]:
    """Every canonical path in a canonical text, subscripts included."""
    found, position = set(), 0
    while position < len(text):
        if text[position] in "'\"":
            position = _skip_literal(text, position)
            continue
        match = _CANONICAL.match(text, position)
        if match is None or (position and (text[position - 1].isalnum() or text[position - 1] in "_.%")):
            position += 1
            continue
        path, position = match.group(), match.end()
        while position < len(text):
            if text[position] == "(":
                close = _closing(text, position)
                if close is None:
                    break
                found |= paths_in(text[position + 1:close])
                position = close + 1
            elif text[position] == "%" and (part := _NAME.match(text, position + 1)):
                path += f"%{part.group()}"
                position = part.end()
            else:
                break
        if "::" in path or "#" in path:
            found.add(path)
    return found


def same_element(left: str, right: str, moved: Collection[str] = ()) -> str:
    """``same``, ``different`` or ``unknown``: whether two references are one element.

    ``moved`` names values assigned between the two. A subscript using one shows
    nothing, however it is spelled: ``k`` and ``k-1`` are one layer once ``k`` went up.
    """
    one, two = parse(left), parse(right)
    if one is None or two is None:
        return "unknown"
    if one[0] != two[0]:
        return "different"
    if len(one[1]) != len(two[1]):
        return "unknown"
    answer = "same"
    for a, b in zip(one[1], two[1]):
        if a == b and not moved:
            if "?" in a:
                answer = "unknown"
            continue
        (at, a), (bt, b) = a.split(":", 1), b.split(":", 1)
        mine, theirs = split_top_level(a), split_top_level(b)
        if at != bt or len(mine) != len(theirs):
            answer = "unknown"
            continue
        for x, y in zip(mine, theirs):
            if "?" in x + y or (moved and (paths_in(x) | paths_in(y)) & set(moved)):
                answer = "unknown"
            elif x != y:
                (p, m), (q, n) = _offset(x), _offset(y)
                if p == q and m != n:
                    return "different"
                answer = "unknown"
    return answer


def covers(whole: str, part: str) -> bool:
    """Whether assigning ``whole`` surely assigns ``part``: itself, its record or its array."""
    one, two = parse(whole), parse(part)
    if one is None or two is None or "?" in whole + part or not (two[0] + "%").startswith(one[0] + "%"):
        return False
    given = dict(text.split(":", 1) for text in two[1])
    for text in one[1]:
        at, inside = text.split(":", 1)
        wanted = split_top_level(inside)
        have = split_top_level(given[at]) if at in given else [":"] * len(wanted)
        if len(wanted) != len(have) or any(x not in (":", y) for x, y in zip(wanted, have)):
            return False
    return True


def _offset(text: str) -> tuple[str, int]:
    """``k-1`` as ``("k", -1)`` and ``2`` as ``("", 2)``."""
    if text.lstrip("+-").isdigit():
        return "", int(text)
    match = re.fullmatch(r"(.+)([+-]\d+)", text)
    return (match.group(1), int(match.group(2))) if match else (text, 0)


# ----------------------------------------------------------- one procedure

@dataclass(frozen=True)
class Factor:
    """A term as literal numbers times everything else."""

    coefficient: Decimal
    parts: tuple[str, ...]


def factors(text: str) -> Factor:
    text = text.strip()
    while text.startswith("(") and _closing(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
    parts, start, position, depth = [], 0, 0, 0
    while position < len(text):
        char = text[position]
        if char in "'\"":
            position = _skip_literal(text, position)
            continue
        depth += (char in "([") - (char in ")]")
        if depth == 0 and char in "+-" and position and text[position - 1] not in "*/eEdD":
            return Factor(Decimal(1), (text,))  # a sum in brackets is one factor
        if char == "*" and depth == 0:
            if text[position:position + 2] == "**":
                position += 2
                continue
            parts.append(text[start:position].strip())
            start = position + 1
        position += 1
    parts.append(text[start:].strip())
    coefficient, rest = Decimal(1), []
    for part in parts:
        try:
            if not _LITERAL.match(part):
                raise InvalidOperation
            coefficient *= Decimal(re.sub(r"_\w+$", "", part).lower().replace("d", "e").replace("q", "e"))
        except InvalidOperation:
            rest.append(part)
    return Factor(coefficient, tuple(rest))


@dataclass
class Raw:
    """One assignment as its routine writes it."""

    ordinal: int
    update: Update
    #: ``add`` (a running sum), ``set``, ``reset`` (to a literal), ``clamp``,
    #: ``scale`` or ``unresolved``.
    operation: str
    terms: list[tuple[str, str, Factor]] = field(default_factory=list)


@dataclass
class Leave:
    ordinal: int
    item: LogicalStatement
    kind: str
    #: Lines of the loop it leaves or restarts; ``None`` for the whole routine.
    loop: tuple[int, int] | None


@dataclass
class Body:
    """What one procedure does, read once however often it is visited."""

    scope: Scope
    raws: list[Raw]
    leaves: list[Leave]
    aliases: dict[str, tuple[int, str]]
    reads: list[tuple[int, str, str]]
    first: dict[int, int]
    ordinals: dict[int, int]


def _is_literal(text: str) -> bool:
    text = text.strip()
    while text.startswith("(") and _closing(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
    return bool(_LITERAL.match(text))


def _operation(update: Update, guards: Iterable[ContextRegion]) -> str:
    """:func:`follow.change`, told apart further where a balance cares."""
    own, kind = spelled(update.target), update.change.operation
    if kind == "accumulates":
        return "add"
    if kind == "sets":
        if not _is_literal(update.expression):
            return "set"
        tested = any(own in spelled(item.statement) for item in guards if item.kind in ("if", "logical if", "else if"))
        return "clamp" if tested else "reset"
    limit = _EXTREMA.match(update.expression)
    if limit and _closing(update.expression, limit.end() - 1) == len(update.expression) - 1:
        parts = [spelled(part) for part in split_top_level(update.expression[limit.end():-1])]
        if parts.count(own) == 1:
            return "clamp"
    if len(update.change.terms) == 1:
        parts = [spelled(part) for part in factors(update.change.terms[0].text).parts]
        if parts.count(own) == 1:
            return "scale"
    return "unresolved"


# --------------------------------------------------------------- one visit

@dataclass(eq=False)
class Visit:
    """A procedure reached through one call site of one other visit."""

    id: int
    body: Body
    parent: "Visit | None" = None
    #: The statement in the parent, and where it comes in the walk.
    line: int = 0
    prefix: Order = ()
    #: Canonical text of each argument passed.
    arguments: dict[str, str] = field(default_factory=dict)
    call: dict[str, Any] = field(default_factory=dict)
    names: dict[tuple[str, tuple[int, ...]], str] = field(default_factory=dict)

    @property
    def scope(self) -> Scope:
        return self.body.scope

    @property
    def name(self) -> str:
        return self.body.scope.proc.name

    @property
    def depth(self) -> int:
        return 0 if self.parent is None else self.parent.depth + 1

    def chain(self, line: int) -> list[tuple["Visit", int]]:
        """``(visit, line)`` from the root down to a statement of this visit."""
        above = self.parent.chain(self.line) if self.parent else []
        return [*above, (self, line)]


@dataclass(frozen=True)
class Flux:
    """One signed term, with what it means anywhere in the walk."""

    sign: str
    text: str
    coefficient: Decimal
    key: str
    paths: frozenset[str]
    #: The component taken of a whole record: ``decomp`` read as ``decomp%n``.
    component: str = ""

    def json(self) -> dict[str, Any]:
        row = {"sign": self.sign, "term": self.text, "coefficient": str(self.coefficient), "means": self.key}
        return {**row, "component_taken": self.component} if self.component else row


@dataclass(eq=False)
class Event:
    """One assignment in one visit."""

    visit: Visit
    raw: Raw
    order: Order
    element: str
    path: str
    fluxes: list[Flux]
    #: ``pool`` or ``budget`` when it is one of those asked about.
    role: str | None = None
    relation: str | None = None
    unreachable: str | None = None

    @property
    def line(self) -> int:
        return self.raw.update.item.line

    @property
    def at(self) -> str:
        return f"{self.visit.scope.file}:{self.line}"

    @property
    def operation(self) -> str:
        return self.raw.operation


@dataclass(frozen=True)
class Tracked:
    role: str
    asked: str
    path: str
    vartype: str | None = None
    units: str | None = None
    is_record: bool = False


# ---------------------------------------------------------------- the walk

class Walk:
    """Every visit below ``root`` that can matter to the tracked paths."""

    def __init__(self, pinned: PinnedSource, root: Scope, bounds: Bounds, only: frozenset[str] = frozenset()):
        self.pinned, self.index, self.bounds, self.only = pinned, pinned.index, bounds, only
        self.visits: list[Visit] = []
        self.events: list[Event] = []
        self.gaps: list[dict[str, Any]] = []
        self.skipped: Counter[str] = Counter()
        self.unselected: Counter[str] = Counter()
        self.cuts: Counter[str] = Counter()
        self.work = 0
        self.tracked: list[Tracked] = []
        #: Calls not followed: order, visit, line, callee.
        self.unfollowed: list[tuple[Order, Visit, int, str]] = []
        #: Calls whose target is not settled: order, visit, statement, callee.
        self.unresolved: list[tuple[Order, Visit, LogicalStatement, str]] = []
        self._lost: dict[str, set[str]] = defaultdict(set)
        self.reads: list[tuple[Order, Visit, int, str, str]] = []
        self._bodies: dict[str, Body] = {}
        self._calls: dict[str, list[tuple[int, LogicalStatement, int, Reference, Scope, bool]]] = {}
        self._closures: dict[str, frozenset[str]] = {}
        self._changers: dict[str, frozenset[str]] = {}
        self._gap_keys: set[tuple] = set()
        self._writes: dict[str, dict[str, list[tuple[Order, Visit, int]]]] = defaultdict(lambda: defaultdict(list))
        self.root = Visit(0, self.body(root))
        self.visits.append(self.root)

    # ------------------------------------------------------------ gaps

    def gap(self, kind: str, message: str, **more: Any) -> None:
        key = (kind, message, str(more.get("at", "")))
        if key not in self._gap_keys:
            self._gap_keys.add(key)
            self.gaps.append({"gap": kind, "message": message, **more})

    # ------------------------------------------------------- a routine

    def regions(self, visit: Visit | Scope, line: int) -> tuple[bool, list[ContextRegion]]:
        """Whether the context is known, and the constructs around a line."""
        scope = visit.scope if isinstance(visit, Visit) else visit
        status, regions, _ = self.index.context_at(scope.proc.name, line)
        return status in ("available", "partial"), regions

    def body(self, scope: Scope) -> Body:
        key = scope.proc.name.lower()
        if key in self._bodies:
            return self._bodies[key]
        names = names_in(self.index, scope)
        first: dict[int, int] = {}
        ordinals = {}
        for number, item in enumerate(scope.statements):
            first.setdefault(item.line, number)
            ordinals[id(item)] = number
        raws, assigned, leaves = [], Counter(), []
        for update in _updates(scope, names):
            guards = [item for item in self.regions(scope, update.item.line)[1] if item.kind != "do"]
            raws.append(Raw(ordinals[id(update.item)], update, _operation(update, guards),
                            [(item.sign, item.text, factors(item.text)) for item in update.change.terms]))
            assigned[update.path] += 1
        touched = {name.lower() for item in scope.statements
                   if (match := _DO_INDEX.search(item.text)) for name in (match.group(1),)}
        for number, item in enumerate(scope.statements):
            text = _LABEL.sub("", item.text)
            guard = _IF.match(text)
            action = text
            if guard and (close := _closing(text, guard.end() - 1)) is not None:
                action = text[close + 1:].strip() or text
            if call := _CALL.match(action):
                begin = _skip_space(action, call.end())
                close = _closing(action, begin) if action[begin:begin + 1] == "(" else None
                target = self.index.procedure(call.group(1))
                rows, problems = _arguments(target, Reference("call", action[begin + 1:close or begin + 1])) if (
                    target) else ([], ["not in the facts"])
                kept = {row["actual"] for row in rows if row["intent"] == "in"} if not problems else set()
                for actual in split_top_level(action[begin + 1:close]) if close is not None else ():
                    actual = _KEYWORD.sub("", actual).strip()
                    if actual not in kept:
                        touched.add((field_path(actual) or "").split("%")[0])
            if leave := _LEAVE.match(action):
                kind = re.sub(r"\s+", " ", leave.group(1).lower())
                loop = None
                if kind in ("cycle", "exit"):
                    loops = [region for region in self.regions(scope, item.line)[1] if region.kind == "do"]
                    named = [region for region in loops if leave.group(2)
                             and re.match(rf"{leave.group(2)}\s*:", region.statement, re.IGNORECASE)]
                    if loops:
                        loop = (named or loops)[-1].body_start, (named or loops)[-1].body_end
                leaves.append(Leave(number, item, kind, loop))
            if jump := _JUMP.match(text):
                self.gap("control_or_alias", f"`{jump.group()}` is not interpreted; paths or names past it may differ.",
                         at=f"{scope.file}:{item.line}")
        for uses in self.index.io_by_file.values():
            touched.update(path.split("%")[0] for use in uses if use.op == "read" and use.procedure.lower() == key
                           for item in use.fields for path in read_targets(item))
        own = {item.name.lower() for item in scope.proc.locals}
        aliases = {}
        for raw in raws:
            source = field_path(raw.update.expression)
            # `min(a, b)` has the shape of an array element; only a variable is copied.
            if source and self.pinned.names.resolve(scope, source.split("%")[0]).kind not in (
                    MODULE_VARIABLE, LOCAL, ARGUMENT):
                source = None
            known, around = self.regions(scope, raw.update.item.line)
            if (raw.update.path in own and assigned[raw.update.path] == 1 and raw.update.path not in touched and source
                    and field_path(raw.update.target) == spelled(raw.update.target) and known and not around
                    and not any(_relation(path, source) for path in assigned) and source.split("%")[0] not in touched):
                aliases[raw.update.path] = raw.ordinal, raw.update.expression
        self._bodies[key] = Body(scope, raws, leaves, aliases, self._read_sites().get(key, []), first, ordinals)
        return self._bodies[key]

    def _read_sites(self) -> dict[str, list[tuple[int, str, str]]]:
        if not hasattr(self, "_all_reads"):
            found: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
            for path, reads in self.index.reads.items():
                for read in reads:
                    found[read.procedure.lower()].append((read.line, path, read.kind))
            self._all_reads = {name: sorted(rows) for name, rows in found.items()}
        return self._all_reads

    # ----------------------------------------------------------- names

    def name(self, visit: Visit, name: str, line: int) -> str:
        """What one name in one visit is called everywhere in the walk."""
        name = name.lower()
        _, regions = self.regions(visit, line)
        loops = [item for item in regions if item.kind == "do"]
        key = name, (*(item.line for item in loops), visit.body.first.get(line, 0))
        if key not in visit.names:
            visit.names[key] = self._name(visit, name, line, loops)
        return visit.names[key]

    def _name(self, visit: Visit, name: str, line: int, loops: list[ContextRegion]) -> str:
        binding = self.pinned.names.resolve(visit.scope, name)
        if binding.kind == MODULE_VARIABLE:
            return f"{binding.owner}::{binding.name}"
        if binding.kind in (LOCAL, ARGUMENT):
            holder: Visit | None = visit
            while holder and holder.name.lower() != binding.owner:
                line, holder = holder.line, holder.parent
            if holder is None:
                return f"?{name}#v{visit.id}"
            if holder is not visit:
                return self.name(holder, name, line)
            if name in visit.arguments:
                return visit.arguments[name]
            for loop in reversed(loops):
                index = _DO_INDEX.search(loop.statement)
                if index and index.group(1).lower() == name:
                    return f"{name}@do{loop.line}#v{visit.id}"
            alias = visit.body.aliases.get(name)
            if alias and alias[0] < visit.body.first.get(line, 0):
                return self.canon(visit, alias[1], line)
            return f"{name}#v{visit.id}"
        if binding.kind == UNRESOLVED:
            return f"?{name}#v{visit.id}"
        return name  # an intrinsic, a function or a type

    def canon(self, visit: Visit, text: str, line: int) -> str:
        """An expression with every name in it made canonical."""
        self.work += 1
        out, position = [], 0
        while position < len(text):
            char = text[position]
            if char in "'\"":
                end = _skip_literal(text, position)
                out.append(text[position:end])
                position = end
                continue
            match = (_NUMBER.match(text, position) if char.isdigit() or char == "." else None) or (
                _DOT_WORD.match(text, position) if char == "." else None)
            if match:
                out.append(spelled(match.group()))
                position = match.end()
                continue
            word = _NAME.match(text, position)
            if word is None:
                out.append("" if char.isspace() else char)
                position += 1
                continue
            after = _skip_space(text, word.end())
            keyword = text[after:after + 1] == "=" and text[after + 1:after + 2] not in ("=", ">")
            component = "".join(out[-1:]) == "%"
            out.append(word.group().lower() if component or keyword else self.name(visit, word.group(), line))
            position = word.end()
        return spelled("".join(out))

    def _record_has(self, visit: Visit, text: str, suffix: str) -> bool:
        path = field_path(text)
        if path is None or not suffix:
            return False
        root, *parts = path.split("%")
        binding = self.pinned.names.resolve(visit.scope, root)
        return bool(binding.vartype) and self.pinned.names.component(
            binding, [*parts, *suffix.strip("%").split("%")])[0] == "known"

    def flux(self, visit: Visit, line: int, sign: str, text: str, found: Factor, suffix: str = "") -> Flux:
        parts, taken = list(found.parts), ""
        if suffix:
            records = [number for number, part in enumerate(parts) if self._record_has(visit, part, suffix)]
            if len(records) == 1:
                parts[records[0]] += suffix
                taken = suffix
            else:  # which operand carries the component is not shown
                return Flux(sign, text, found.coefficient, f"?{spelled(text)}#v{visit.id}", frozenset(), suffix)
        # A call passes an expression as `(a*b)`; open it so it matches `a*b`.
        coefficient, keys, waiting = found.coefficient, [], [self.canon(visit, part, line) for part in parts]
        while waiting:
            inner = factors(waiting.pop())
            coefficient *= inner.coefficient
            if len(inner.parts) == 1:
                keys.append(inner.parts[0])
            else:
                waiting.extend(inner.parts)
        key = "*".join(sorted(keys))
        return Flux(sign, text, coefficient, key, frozenset(paths_in(key)), taken)

    # -------------------------------------------------------- the calls

    def calls(self, body: Body) -> list[tuple[int, LogicalStatement, int, Reference, Scope, bool]]:
        """Every call of a routine that resolves to a routine in the facts, in order."""
        scope = body.scope
        key = scope.proc.name.lower()
        if key in self._calls:
            return self._calls[key]
        rows, covered = [], set()

        def lost(callee: str, problem: dict[str, Any], lines: list[str]) -> None:
            self._lost[key].add(callee.lower())
            self.gap("call", f"Calls to {callee} in {scope.proc.name} are not followed: {problem['message']}",
                     reason=problem["reason"], at=", ".join(lines))

        for callee in self.index.callees_of(scope.proc.name):
            if self.index.procedure(callee) is None:
                continue
            try:
                found, target = call_sites(self.pinned, scope, callee), self.pinned.scope(callee)
            except Unverifiable as problem:
                lost(callee, problem.json(), [f"{scope.file}:{scope.start}"])
                covered.add(callee.lower())
                continue
            if found.disputed:
                self.gap("call", f"The parser and the text disagree on calls to {callee}.", at=", ".join(found.disputed))
            if found.refusal and found.refusal["reason"] != "other_target":
                lost(callee, found.refusal, [f"{scope.file}:{item.line}" for item in found.withheld])
                covered.add(callee.lower())
            if not found.refusal:
                covered.add(callee.lower())
            rows += [(body.ordinals[id(site.statement)], site.statement, reference, target, False)
                     for site in found.sites for reference in site.references]
        for number, item in enumerate(scope.statements):
            text = _LABEL.sub("", item.text)
            guard = _IF.match(text)
            if guard and (close := _closing(text, guard.end() - 1)) is not None:
                text = text[close + 1:].strip()
            match = _CALL.match(text)
            written = re.sub(r"\s+", "", match.group(1)).lower() if match else ""
            if not match or written in covered:
                continue
            binding = self.pinned.names.resolve(scope, written) if "%" not in written else None
            if written == key:
                self.gap("cycle", f"{scope.proc.name} calls itself; that call is not followed.",
                         at=f"{scope.file}:{item.line}")
            elif binding and binding.kind == PROCEDURE:
                try:
                    target = self.pinned.scope(binding.name)
                except Unverifiable as problem:
                    lost(written, problem.json(), [f"{scope.file}:{item.line}"])
                    continue
                if f"{target.file}:{target.start}" == binding.at:
                    rows += [(number, item, reference, target, True) for reference in references(item.text, written)]
                else:
                    lost(written, {"reason": "other_target", "message": binding.describe()}, [f"{scope.file}:{item.line}"])
            else:
                why = binding.describe() if binding else "a type-bound or pointer call"
                lost(written, {"reason": "unresolved_name", "message": why}, [f"{scope.file}:{item.line}"])
        rows.sort(key=lambda row: row[0])
        seen: Counter[int] = Counter()
        self._calls[key] = []
        for number, item, reference, target, renamed in rows:
            seen[number] += 1
            self._calls[key].append((number, item, seen[number], reference, target, renamed))
        return self._calls[key]

    def closure(self, name: str) -> frozenset[str]:
        """A routine and everything it can call, by the facts."""
        key = name.lower()
        if key not in self._closures:
            seen, waiting = {key}, [key]
            while waiting:
                for callee in self.index.callees_of(waiting.pop()):
                    if callee.lower() not in seen:
                        seen.add(callee.lower())
                        waiting.append(callee.lower())
            self._closures[key] = frozenset(seen)
        return self._closures[key]

    def _spellings(self, path: str) -> list[str]:
        root, _, rest = path.partition("%")
        name = root.partition("::")[2]
        return [f"{local}%{rest}" if rest else local for local in self.pinned.names.import_spellings(name)] if name else []

    def changers(self, path: str) -> frozenset[str]:
        """Routines with an assignment spelled like ``path``. Used to prune, so it may hold too many."""
        if path not in self._changers:
            found = set()
            for spelling in self._spellings(path):
                found |= {site.rpartition(":")[0].lower() for key, sites in self.index.writers.items()
                          if _relation(key, spelling) for site in sites}
                found |= {use.procedure.lower() for uses in self.index.io_by_file.values() for use in uses
                          if use.op == "read" and any(_relation(item, spelling) for text in use.fields
                                                      for item in read_targets(text))}
            self._changers[path] = frozenset(found)
        return self._changers[path]

    def _touching(self) -> frozenset[str]:
        found: set[str] = set()
        for item in self.tracked:
            found |= self.changers(item.path)
            for spelling in self._spellings(item.path):
                found |= {read.procedure.lower() for key, reads in self.index.reads.items()
                          if _relation(key, spelling) for read in reads}
        return frozenset(found)

    def run(self, tracked: list[Tracked]) -> None:
        self.tracked = tracked
        self._touch = self._touching()
        self._visit(self.root, (self.root.name.lower(),))
        self.events.sort(key=lambda item: item.order)
        self.reads.sort(key=lambda item: item[0])
        for table in self._writes.values():
            for rows in table.values():
                rows.sort(key=lambda row: row[0])

    def related(self, path: str) -> tuple[Tracked, str] | None:
        for item in self.tracked:
            if relation := _relation(path, item.path):
                return item, relation
        return None

    def _visit(self, visit: Visit, active: tuple[str, ...]) -> None:
        self.work += len(visit.scope.statements)
        self._record(visit)
        followed, calls = 0, self.calls(visit.body)
        for callee in sorted(self._lost.get(visit.name.lower(), ())):
            self.unresolved += [((*visit.prefix, number, 0, 0), visit, item, callee)
                                for number, item in enumerate(visit.scope.statements)
                                if re.search(rf"(?<![\w%]){re.escape(callee)}(?!\w)", re.sub(r"\s*%\s*", "%", item.text), re.IGNORECASE)]
        for number, item, reference_number, reference, target, renamed in calls:
            order = (*visit.prefix, number, 0, reference_number)
            callee, at = target.proc.name, f"{visit.scope.file}:{item.line}"
            rows, problems = _arguments(target.proc, reference)
            if problems:
                self.gap("arguments", "; ".join(problems), at=at, statement=item.text)
            passed, carried = {}, []
            for row in rows:
                canonical = self.canon(visit, row["actual"], item.line)
                parsed = parse(canonical)
                passed[row["dummy"].lower()] = canonical if parsed or _is_literal(canonical) else f"({canonical})"
                hit = self.related(parsed[0]) if parsed else next(
                    (self.related(path) for path in sorted(paths_in(canonical)) if self.related(path)), None)
                if hit:
                    carried.append({**row, "carries": hit[0].asked, "relation": hit[1] if parsed else "in_expression",
                                    "means": canonical,
                                    "renamed": (field_path(row["actual"]) or "").split("%")[-1] != row["dummy"].lower()})
            inner = any(host is visit.scope.proc for host in target.hosts)
            touches = bool(self.closure(callee) & self._touch) or bool(carried) or (
                inner and any("#" in item.path for item in self.tracked))
            stop = None
            if not touches:
                stop = "not_related"
            elif self.only and callee.lower() not in self.only:
                stop = "not_selected"
            elif callee.lower() in active:
                stop = "cycle"
            elif len(active) > self.bounds.depth:
                stop = "depth"
            elif followed >= self.bounds.fanout:
                stop = "fanout"
            elif len(self.visits) >= self.bounds.visits:
                stop = "visits"
            elif self.work >= self.bounds.work:
                stop = "work"
            if stop:
                self.unfollowed.append((order, visit, item.line, callee))
                for row in rows:
                    parsed = parse(passed[row["dummy"].lower()])
                    if parsed and row["intent"] != "in":
                        self._write(parsed[0], order, visit, item.line)
                if stop == "not_related":
                    self.skipped[callee] += 1
                elif stop == "not_selected":
                    self.cuts[stop] += 1
                    self.unselected[callee] += 1
                else:
                    self.cuts[stop] += 1
                    self.gap(stop, {
                        "cycle": f"{callee} is already being followed; this call back to it is not.",
                    }.get(stop, f"{callee} can reach the value, but the {stop} limit "
                          f"({getattr(self.bounds, stop, '')}) stopped the walk here."), at=at, callee=callee)
                continue
            followed += 1
            child = Visit(len(self.visits), self.body(target), visit, item.line, order, passed, {
                "form": reference.form, "carried_by": carried, "renamed_import": renamed,
                "call_in_statement": reference_number, "item": item})
            self.visits.append(child)
            self._visit(child, (*active, callee.lower()))

    def _write(self, path: str, order: Order, visit: Visit, line: int) -> None:
        self._writes[path.split("%")[0]][path].append((order, visit, line))

    def _record(self, visit: Visit) -> None:
        leaf = next((f"%{item.path.rsplit('%', 1)[1]}" for item in self.tracked if item.role == "pool"
                     and "%" in item.path), "")
        for raw in visit.body.raws:
            line, order = raw.update.item.line, (*visit.prefix, raw.ordinal, 1)
            element = self.canon(visit, raw.update.target, line)
            parsed = parse(element)
            if parsed is None:
                if any(self.related(path) for path in paths_in(element)):
                    self.gap("target", "This changes a value passed as an expression, not the pool.",
                             at=f"{visit.scope.file}:{line}")
                continue
            hit = self.related(parsed[0])
            suffix = ""
            if hit and hit[1] == "containing_record":
                suffix = hit[0].path[len(parsed[0]):]
                element, parsed = element + suffix, (hit[0].path, parsed[1])
            elif not hit and self._record_has(visit, raw.update.target, leaf):
                suffix = leaf
                element, parsed = element + suffix, (parsed[0] + suffix, parsed[1])
            event = Event(visit, raw, order, element, parsed[0], [
                self.flux(visit, line, sign, text, found, suffix) for sign, text, found in raw.terms],
                hit[0].role if hit else None, hit[1] if hit else None)
            self.events.append(event)
            self._write(parsed[0][:len(parsed[0]) - len(suffix)] if suffix else parsed[0], order, visit, line)
        for number, item in enumerate(visit.scope.statements):
            if "=>" in item.text and "::" not in item.text and not re.match(r"use\b", item.text, re.IGNORECASE):
                aimed = paths_in(self.canon(visit, item.text.partition("=>")[2], item.line))
                if any(path.startswith("?") or self.related(path) for path in aimed):
                    self.gap("alias", "A pointer is set to the value. What is changed through it is not credited to it.",
                             at=f"{visit.scope.file}:{item.line}", statement=item.text)
            if index := _DO_INDEX.match(re.sub(r"^\w+\s*:\s*", "", _LABEL.sub("", item.text))):
                self._write(self.name(visit, index.group(1), item.line), (*visit.prefix, number, 1), visit, item.line)
        for line, path, kind in visit.body.reads:
            if kind == "index" or line not in visit.body.first:
                continue
            root, _, rest = path.partition("%")
            parsed = parse(self.name(visit, root, line))
            if parsed is None:
                continue
            whole = f"{parsed[0]}%{rest}" if rest else parsed[0]
            if "?" in whole and any(name.split("%")[0] == root for item in self.tracked
                                    for name in self._spellings(item.path)):
                self.gap("alias", f"What {root} means in {visit.name} is not settled: "
                         f"{self.pinned.names.resolve(visit.scope, root).describe()}.", at=f"{visit.scope.file}:{line}")
            if self.related(whole):
                self.reads.append(((*visit.prefix, visit.body.first[line], 1), visit, line, whole, kind))
        for uses in self.index.io_by_file.values():
            for use in uses:
                if use.op == "read" and use.procedure.lower() == visit.name.lower():
                    for text in use.fields:
                        for path in read_targets(text):
                            root, _, rest = path.partition("%")
                            parsed = parse(self.name(visit, root, use.line))
                            whole = f"{parsed[0]}%{rest}" if parsed and rest else parsed[0] if parsed else ""
                            if whole:
                                self._write(whole, (*visit.prefix, visit.body.first.get(use.line, 0), 1), visit, use.line)
                            if whole and self.related(whole):
                                self.gap("read_from_file", "A READ also fills the value.",
                                         at=f"{visit.scope.file}:{use.line}", file=use.file)

    # ------------------------------------------------- order and change

    def writes(self, paths: Iterable[str], first: Order, last: Order) -> Iterator[tuple[Order, Visit, int]]:
        """Writes to any of ``paths`` strictly between two places in the text."""
        for path in paths:
            for key, rows in self._writes.get(path.split("%")[0], {}).items():
                if _relation(key, path):
                    low = bisect_right(rows, first, key=lambda row: row[0])
                    yield from rows[low:bisect_left(rows, last, key=lambda row: row[0])]

    def hidden_changes(self, paths: Iterable[str], first: Order, last: Order) -> list[str]:
        """Calls between two places that were not followed and can assign one of ``paths``."""
        paths = [path for path in paths if "::" in path]
        return sorted({f"{visit.scope.file}:{line} ({callee})" for order, visit, line, callee in self.unfollowed
                       if first < order < last and any(self.closure(callee) & self.changers(path) for path in paths)})
