"""Which values of a switch lead into each branch, and what that branch holds.

The lexical regions come from :mod:`context`; this module only asks what a
branch's condition says about one variable. Other terms are never guessed. For
each value the condition is true, false, or depends on something else, so a
branch has two answers that must not be run together:

``enters_when``    these values are enough, whatever the other terms are
``possible_when``  these values do not rule the branch out

Both assume control reaches the construct. Neither says that it did.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from tamandua.index.build import _LOGICAL_RE, _top_level, _unparenthesise, if_condition
from tamandua.index.context import _CONSTRUCT, ContextEvidence, ContextRegion, _classify
from tamandua.index.names import PROCEDURE
from tamandua.index.pinned import PinnedSource, Scope
from tamandua.index.reads import _CALL, _DO_WHILE, _IF, _IO, _LABEL, LogicalStatement, _assignment, _closing, _designator
from tamandua.index.switches import _bare, _branches, _case, _tests

#: A run of whole numbers; ``None`` is an open end.
Range = tuple[int | None, int | None]

_LEAVES = re.compile(r"^(return|exit|cycle|(?:error\s+)?stop|go\s*to)\b", re.IGNORECASE)
_WORD = re.compile(r"^#?\s*([A-Za-z_]\w*)")
KINDS = ("call", "assignment", "io", "leaves", "other")


# --------------------------------------------------------------- conditions

@dataclass(frozen=True)
class Condition:
    """A logical expression, split at its operators. Leaves keep their text."""

    kind: str  # and, or, not, eqv, neqv, test, unread, other
    parts: tuple["Condition", ...] = ()
    text: str = ""
    test: dict[str, Any] | None = None

    def holds(self, value: int) -> bool | None:
        """Whether it is true when the switch has this value; ``None`` when that is not enough to say."""
        if self.kind == "test":
            assert self.test is not None
            return _holds(self.test, value)
        if self.kind in ("unread", "other"):
            return None
        found = [part.holds(value) for part in self.parts]
        if self.kind == "not":
            return None if found[0] is None else not found[0]
        if self.kind in ("and", "or"):
            decided = self.kind == "or"  # One true part settles .or., one false part .and.
            return decided if decided in found else None if None in found else not decided
        return None if None in found else (found[0] == found[1]) is (self.kind == "eqv")

    def leaves(self, negated: bool = False) -> Iterable[tuple["Condition", bool]]:
        """Every leaf, and whether an odd number of ``.not.`` applies to it."""
        if not self.parts:
            yield self, negated
        for part in self.parts:
            yield from part.leaves(negated != (self.kind == "not"))


def _holds(test: dict[str, Any], value: int) -> bool:
    if test["relation"] == "range":
        return (test["from"] is None or test["from"] <= value) and (test["to"] is None or value <= test["to"])
    other = test["value"]
    return {"==": value == other, "/=": value != other, "<": value < other, "<=": value <= other,
            ">": value > other, ">=": value >= other}[test["relation"]]


def mentions(text: str, path: str) -> bool:
    """Whether the text names the path itself, not ``a%pet`` inside ``a%petfile``."""
    return re.search(rf"(?<![\w%]){re.escape(path)}(?!\w)", re.sub(r"\s+", "", _bare(text))) is not None


def read_condition(text: str, path: str) -> Condition:
    text = _unparenthesise(text)
    operators = [(begin, end, text[begin + 1:end - 1].lower()) for begin, end in _top_level(text, _LOGICAL_RE)]
    # Loosest first; the last .eqv. or .neqv. is applied last.
    loosest = [item for item in operators if item[2] in ("eqv", "neqv")][-1:]
    for word in ("or", "and"):
        loosest = loosest or [item for item in operators if item[2] == word]
    if loosest:
        parts, start = [], 0
        for begin, end, _ in [*loosest, (len(text), len(text), "")]:
            parts.append(read_condition(text[start:begin], path))
            start = end
        return Condition(loosest[0][2], tuple(parts))
    if operators:
        return Condition("not", (read_condition(text[operators[0][1]:], path),))
    if not mentions(text, path):
        return Condition("other", text=text)
    tests, unread = _tests(text, path)
    return Condition("test", text=text, test=tests[0]) if tests and not unread else Condition("unread", text=text)


def _condition_of(statement: str) -> str | None:
    """What an ``if``, ``else if`` or ``do while`` tests; ``None`` for anything else."""
    text = _CONSTRUCT.sub("", _LABEL.sub("", statement))
    if loop := _DO_WHILE.match(text):
        close = _closing(text, loop.end() - 1)
        return None if close is None else text[loop.end():close]
    return if_condition(text)


# ------------------------------------------------------------------- values

def _cells(tests: Iterable[dict[str, Any]]) -> list[Range]:
    """The whole numbers cut so that every value in a cell answers each test alike."""
    named = sorted({test[key] for test in tests for key in ("value", "from", "to") if test.get(key) is not None})
    if not named:
        return [(None, None)]
    cells: list[Range] = [(None, named[0] - 1)]
    for here, following in zip(named, [*named[1:], None]):
        cells.append((here, here))
        if following is None or following > here + 1:
            cells.append((here + 1, None if following is None else following - 1))
    return cells


def _one(cell: Range) -> int:
    first, last = cell
    return first if first is not None else last if last is not None else 0


def describe(cells: Iterable[Range]) -> dict[str, Any]:
    """Cells joined into ranges, and the same in words."""
    ranges: list[list[int | None]] = []
    for first, last in cells:
        if ranges and ranges[-1][1] is not None and first == ranges[-1][1] + 1:
            ranges[-1][1] = last
        else:
            ranges.append([first, last])
    if not ranges:
        return {"text": "no value", "ranges": []}
    if ranges[0][0] is None and ranges[-1][1] is None:
        # Two neighbouring ranges leave out what lies between them.
        gaps = [(left[1] + 1, right[0] - 1) for left, right in zip(ranges, ranges[1:])]  # type: ignore[operator]
        text = f"any value except {_words(gaps)}" if gaps else "any value"
    else:
        text = _words(ranges)
    return {"text": text, "ranges": ranges}


def _words(ranges: Iterable[Any]) -> str:
    return " or ".join(
        str(first) if first == last else f"{last} or less" if first is None else f"{first} or more" if last is None
        else f"{first} or {last}" if last == first + 1 else f"{first} to {last}" for first, last in ranges)


# ------------------------------------------------------------------ branches

@dataclass
class Branch:
    """One branch of a construct that tests the switch."""

    kind: str
    line: int
    statement: str
    enters: dict[str, Any]
    possible: dict[str, Any]
    other_terms: list[str]
    #: The lines it covers; ``None`` when it holds nothing.
    region: ContextRegion | None
    earlier: tuple[ContextEvidence, ...] = ()
    #: The statement of a one-line ``if``.
    action: str | None = None

    @property
    def needs(self) -> int | None:
        """The one value without which the branch cannot be taken, if there is just one."""
        ranges = self.possible["ranges"]
        single = len(ranges) == 1 and ranges[0][0] is not None and ranges[0][0] == ranges[0][1]
        return ranges[0][0] if single else None


@dataclass
class Construct:
    """One ``if`` chain or ``select case`` that tests the switch."""

    scope: Scope
    opening: LogicalStatement
    #: Every line in it that names the switch.
    tested_at: set[int]
    branches: list[Branch] = field(default_factory=list)
    #: Branches the switch has no say in.
    independent: int = 0
    gaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def at(self) -> str:
        return f"{self.scope.file}:{self.opening.line}"


def _judge(kind: str, line: int, statement: str, condition: Condition, cells: list[Range],
           region: ContextRegion | None, **more: Any) -> Branch:
    answers = [(cell, condition.holds(_one(cell))) for cell in cells]
    others = list(dict.fromkeys(leaf.text for leaf, _ in condition.leaves() if leaf.kind in ("other", "unread")))
    return Branch(kind, line, statement, describe(cell for cell, answer in answers if answer),
                  describe(cell for cell, answer in answers if answer is not False), others, region, **more)


def _negated(condition: Condition) -> Condition:
    return Condition("not", (condition,))


def constructs(pinned: PinnedSource, observed: list[dict[str, Any]], path: str) -> list[Construct]:
    """Group the tests of a switch by construct and work out each branch once."""
    found: dict[tuple[str, int, str], Construct] = {}
    for row in observed:
        local = row.get("local_path", path)
        scope = pinned.scope(row["procedure"])
        line = int(row["at"].rpartition(":")[2])
        item = next(item for item in scope.statements if item.line == line and item.text == row["statement"])
        built = _construct(pinned, scope, item, row, local)
        key = scope.proc.name.lower(), built.opening.line, built.opening.text
        if key in found:
            found[key].tested_at.add(line)
        else:
            found[key] = built
    return sorted(found.values(), key=lambda item: (item.scope.file, item.opening.line))


def _construct(pinned: PinnedSource, scope: Scope, item: LogicalStatement, row: dict[str, Any], path: str) -> Construct:
    built = Construct(scope, item, {item.line})

    def gap(name: str, message: str) -> Construct:
        built.gaps.append({"gap": name, "at": f"{scope.file}:{item.line}", "statement": item.text, "message": message})
        return built

    marker = _classify(item.text)
    kind = marker[0] if marker else ""
    context = pinned.index.contexts.get(scope.proc.name.lower())
    if context is None or context.unresolved is not None:
        return gap("unknown_branches", "The control structure of this routine could not be read"
                   + (f" ({context.unresolved.message})." if context and context.unresolved else "."))
    if kind == "logical if":
        code = _LABEL.sub("", item.text)
        close = _closing(code, _IF.match(code).end() - 1)  # type: ignore[union-attr]
        condition = read_condition(_condition_of(item.text) or "", path)
        built.branches = [_judge("logical if", item.line, item.text, condition, _cells_of([condition]),
                                 ContextRegion(kind, item.line, item.text, item.line, item.end_line),
                                 action=code[close + 1:].strip())]  # type: ignore[operator]
        return _with_unread(built, [condition])
    if kind == "select case":
        built = _select(pinned, built, row)
    elif kind in ("if", "else if"):
        members = _chain(context.regions, item)
        if members is None:
            return gap("unknown_branches", "An empty ELSE IF ends this construct, so what comes before it is not known.")
        built = _if_chain(built, members, path)
    else:
        return gap("unsupported_construct", f"Branches of {row['construct']} are not worked out.")
    shared = [note.line for note in context.ambiguous for branch in built.branches
              if note.line <= branch.line <= note.end_line
              or branch.region and note.line <= branch.region.body_end + 1 <= note.end_line]
    if shared:
        built.branches, built.independent = [], 0
        return gap("unknown_branches", "Another statement shares a line with this construct, so its limits are not "
                   f"certain (line {min(shared)}).")
    return built


def _cells_of(conditions: Iterable[Condition]) -> list[Range]:
    return _cells(leaf.test for condition in conditions for leaf, _ in condition.leaves() if leaf.test)


def _with_unread(built: Construct, conditions: Iterable[Condition]) -> Construct:
    unread = list(dict.fromkeys(leaf.text for condition in conditions for leaf, _ in condition.leaves()
                                if leaf.kind == "unread"))
    for text in unread:
        built.gaps.append({"gap": "unread_test", "at": built.at, "part": text, "message":
                           "Names the switch but does not compare it with a whole number, so it is left open."})
    return built


def _chain(regions: list[ContextRegion], item: LogicalStatement) -> list[ContextRegion] | None:
    """The regions of the ``if`` construct a statement belongs to. Empty branches have none."""
    here = item.line, item.text
    root = here if (marker := _classify(item.text)) and marker[0] == "if" else None
    chains = [region for region in regions if region.kind in ("if", "else if", "else")]
    for region in chains:
        headers = [(prior.line, prior.statement) for prior in region.prior_tests_false]
        if here in [*headers, (region.line, region.statement)]:
            root = headers[0] if headers else here
            break
    if root is None:
        return None
    return [region for region in chains if root == (
        (region.prior_tests_false[0].line, region.prior_tests_false[0].statement) if region.prior_tests_false
        else (region.line, region.statement))]


def _if_chain(built: Construct, members: list[ContextRegion], path: str) -> Construct:
    regions = {(region.line, region.statement): region for region in members}
    headers = {(prior.line, prior.statement): None for region in members for prior in region.prior_tests_false}
    headers.update(dict.fromkeys(regions))
    headers = dict.fromkeys(sorted(headers or {(built.opening.line, built.opening.text): None}))
    first = next(iter(headers))
    built.opening = next(item for item in built.scope.statements if (item.line, item.text) == first)
    own = {header: read_condition(text, path) for header in headers
           if (text := _condition_of(header[1])) is not None}
    cells, earlier = _cells_of(own.values()), []
    for header in headers:
        # Reached only when every test before it was false.
        needed = [_negated(own[before]) for before in earlier] + ([own[header]] if header in own else [])
        region = regions.get(header)
        branch = _judge("else" if header not in own else "else if" if earlier else "if", header[0], header[1],
                        Condition("and", tuple(needed)), cells, region,
                        earlier=tuple(ContextEvidence(*before) for before in earlier))
        if len({Condition("and", tuple(needed)).holds(_one(cell)) for cell in cells}) > 1 or any(
                leaf.kind == "unread" for part in needed for leaf, _ in part.leaves()):
            built.branches.append(branch)
        else:
            built.independent += 1
        if header in own:
            earlier.append(header)
    return _with_unread(built, own.values())


def _select(pinned: PinnedSource, built: Construct, row: dict[str, Any]) -> Construct:
    if "branches" not in row:
        built.gaps.append({"gap": "unsupported_construct", "at": built.at, "statement": built.opening.text,
                           "message": "This select is not on the switch alone, so its cases are not worked out."})
        return built
    _, unread, _, _ = _branches(pinned, built.scope, built.opening)
    regions = {(region.line, region.statement): region
               for region in pinned.index.contexts[built.scope.proc.name.lower()].regions
               if region.kind in ("case", "case default")}
    cases = {}
    for branch in row["branches"]:
        parts = tuple(Condition("test", test=test) for test in branch["tests"])
        # A case whose values are not all literals may select more than is shown.
        missing = () if branch.get("default") or not unread else _unread_case(branch)
        cases[branch["at"], branch["statement"]] = Condition("or", (*parts, *missing))
    cells = _cells_of(cases.values())
    for branch in row["branches"]:
        line, key = int(branch["at"].rpartition(":")[2]), (branch["at"], branch["statement"])
        condition = cases[key] if not branch.get("default") else _negated(Condition("or", tuple(
            case for name, case in cases.items() if name != key)))
        built.branches.append(_judge("case default" if branch.get("default") else "case", line, branch["statement"],
                                     condition, cells, regions.get((line, branch["statement"]))))
    for text in unread:
        built.gaps.append({"gap": "unread_test", "at": built.at, "part": text,
                           "message": "A case value that is not a whole number is left open."})
    return built


def _unread_case(branch: dict[str, Any]) -> tuple[Condition, ...]:
    return tuple(Condition("unread", text=text) for text in _case(branch["statement"])[1])


# --------------------------------------------------------- guarded statements

def _action(text: str) -> tuple[str, str, str] | None:
    """``(kind, name, statement)`` of what a statement does, or ``None`` for one that only opens or closes a block."""
    code = _LABEL.sub("", text)
    marker = _classify(code)
    if marker and marker[0] == "logical if":
        code = code[_closing(code, _IF.match(code).end() - 1) + 1:].strip()  # type: ignore[union-attr,operator]
    elif marker and marker[0] != "unsupported":
        return None
    if match := _LEAVES.match(code):
        return "leaves", re.sub(r"\s+", " ", match.group(1).lower()), code
    if match := _CALL.match(code):
        return "call", re.sub(r"\s+", "", match.group(1)).lower(), code
    if not (marker and marker[0] == "unsupported") and (assigned := _assignment(code)):
        return "assignment", _designator(assigned[0], 0).path, code
    if match := _IO.match(code):
        return "io", match.group(1).lower(), code
    word = _WORD.match(code)
    return "other", word.group(1).lower() if word else "", code


def guarded(pinned: PinnedSource, built: Construct, branch: Branch) -> list[dict[str, Any]]:
    """The statements lexically inside one branch, each with the tests and loops between it and the branch."""
    region, scope, rows = branch.region, built.scope, []
    if region is None:
        return rows
    for item in scope.statements:
        if not region.body_start <= item.line <= region.body_end or (
                branch.action is not None and item.text != branch.statement):
            continue
        did = _action(item.text)
        if did is None:
            continue
        kind, name, code = did
        row: dict[str, Any] = {"branch": f"{scope.file}:{branch.line}", "kind": kind, "name": name,
                               "at": f"{scope.file}:{item.line}", "statement": code,
                               "source_lines": pinned.lines(scope.file, item.line, item.end_line)}
        if branch.action is None:
            status, around, notes = pinned.index.context_at(scope.proc.name, item.line)
            row["within"] = [
                {"kind": inner.kind, "at": f"{scope.file}:{inner.line}", "statement": inner.statement,
                 **({"earlier_tests_false": [f"{prior.statement} (line {prior.line})"
                                             for prior in inner.prior_tests_false]} if inner.prior_tests_false else {})}
                for inner in around if inner.line > branch.line and region.body_start <= inner.body_start
                and inner.body_end <= region.body_end]
            if status not in ("available", "partial"):
                row["within_is"] = f"{status}: another statement shares this line, so nearer tests or loops may be missing"
            elif any(region.body_start <= note.line <= item.line for note in notes):
                row["within_is"] = "partial: a WHERE, FORALL or arithmetic IF before this line is not shown as a test"
        if kind == "call":
            bound = pinned.names.resolve(scope, name) if "%" not in name else None
            row["defined_at"] = bound.at if bound and bound.kind == PROCEDURE else None
        rows.append(row)
    return rows


def leaves(rows: list[dict[str, Any]]) -> list[str]:
    """Where a branch can skip what follows its construct: ``return``, ``stop``, or leaving an outer loop."""
    return [row["at"] for row in rows if row["kind"] == "leaves" and not (
        row["name"] in ("exit", "cycle") and len(row["statement"].split()) == 1
        and any(inner["kind"] == "do" for inner in row.get("within", ())))]
