"""What an overloaded operator does to each field, and what to make of it.

:mod:`tamandua.index.operators` says which function ``hrc_a(j) = hrc_a(j) /
time%yrs_prt`` calls. This says what that function does to the record, field by
field, and sorts what looks odd into three piles:

``needs_review``
    The source shows a field dropped, overwritten or combined another way, and
    nothing indexed accounts for it.
``explained``
    The same, with an indexed reason why it may not matter: the caller assigns
    the field itself before using the record, nothing calls the function, the
    record is never output or read, or the repeat is identical.
``unknown``
    The index cannot tell.

None of these is a model error. They are places in the source to read. Units,
time periods and the values a run produces are not looked at.

Everything is worked out from stored facts when asked, so a bundled snapshot
answers with neither the parser nor the source present.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from tamandua.index.build import SourceIndex, field_path, path_prefixes
from tamandua.index.context import ContextRegion, _classify
from tamandua.index.layouts import _type_name
from tamandua.index.operators import (
    ExpressionError, Node, OperatorFunction, OperatorUse, RecordType, parse_expression,
)
from tamandua.index.reads import _IF, _LABEL, _assignment, _closing, split_statements

NEEDS_REVIEW, EXPLAINED, UNKNOWN = "needs_review", "explained", "unknown"

NOT_INDEXED = ("not indexed -- these facts predate operator resolution (index format 9); "
               "rebuild with swatplus-build")

#: What an operator symbol says it does. ``//``, ``**`` and ``.x.`` operators
#: say nothing: SWAT+ uses ``//`` to average some fields and carry the rest.
EXPECTED = {"+": "add", "-": "subtract", "*": "multiply", "/": "divide"}

LIMITS = (
    "Static source evidence only. Nothing here was run, and no finding confirms a model error.",
    "Units and time periods are not compared, and guards are shown as written, never evaluated.",
    "A later assignment counts as handling a field only when it replaces the same element in the same "
    "procedure, branch and loop pass, with no read, call or branch in between. A RETURN or GOTO between "
    "the two is not seen.",
    "Assignments through pointers, aliases, or a routine the record is passed to are not followed.",
)


# ------------------------------------------------------- one function's fields


@dataclass
class FieldAssignment:
    line: int
    statement: str
    #: ``add``, ``subtract``, ``multiply``, ``divide``, ``carry`` (copied
    #: unchanged from an operand), ``constant`` or ``other``.
    operation: str
    detail: str | None = None
    #: ``(construct, branch)`` pairs enclosing it, outermost first.
    branches: tuple[tuple[int, int], ...] = ()
    loops: tuple[str, ...] = ()


@dataclass
class FieldEffect:
    name: str
    declared_at: str
    initial: str | None
    assignments: list[FieldAssignment] = field(default_factory=list)
    #: ``assigned``, ``conditional`` (not on every path), ``whole_record``
    #: (only by an assignment to the whole result), ``missing`` or ``unknown``.
    status: str = "missing"

    @property
    def operations(self) -> list[str]:
        return list(dict.fromkeys(item.operation for item in self.assignments))


@dataclass
class Finding:
    kind: str
    field: str
    message: str
    #: ``file:line`` sites with the statement at each.
    evidence: list[dict[str, str]] = field(default_factory=list)


@dataclass
class FunctionEffects:
    function: OperatorFunction
    operators: list[str]
    interfaces: list[str]
    record: RecordType | None
    fields: list[FieldEffect] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class _Construct:
    ident: int
    kind: str
    branch: int = 0
    exhaustive: bool = False


def _strip(node: Node) -> Node:
    while node.kind == "group":
        node = node.children[0]
    return node


def _references(node: Node) -> Iterable[Node]:
    if node.kind == "reference":
        yield node
        for _, arguments in node.parts:
            for argument in arguments or ():
                yield from _references(argument)
    for child in node.children:
        yield from _references(child)


def _names(node: Node) -> list[str]:
    return [name for name, _ in node.parts]


_FLIPPED = {"add": "add", "multiply": "multiply"}


def _operation(text: str, component: str, records: list[str], scalars: list[str],
               result: str) -> tuple[str, str | None]:
    """How one right-hand side combines the operands' values of a field."""
    try:
        node = _strip(parse_expression(text))
    except ExpressionError:
        return "other", "the expression was not parsed"

    def role(item: Node) -> str | None:
        """An operand's own value of this field, or a scalar operand."""
        item = _strip(item)
        if item.kind != "reference":
            return None
        names = _names(item)
        if len(names) == 2 and names[0] in records and names[1] == component:
            return names[0]
        return names[0] if len(names) == 1 and names[0] in scalars else None

    fields = {(names[0], names[1]) for item in _references(node)
              if len(names := _names(item)) > 1 and names[0] in (*records, result)}
    if any(name == result for name, _ in fields):
        return "other", "reads the result it is building"
    if fields and all(name != component for _, name in fields):
        others = ", ".join(sorted({f"{root}%{name}" for root, name in fields}))
        return "other", f"uses {others}, not {component}"
    if node.kind == "binary" and node.value in EXPECTED:
        # `hru1%act_sta_n + hru2%act_sta_p`: its own value on one side only.
        sides = [_names(item) for child in node.children if (item := _strip(child)).kind == "reference"]
        if len(sides) == 2 and all(len(names) == 2 and names[0] in records for names in sides):
            others = sorted({"%".join(names) for names in sides if names[1] != component})
            if others:
                return "other", f"uses {', '.join(others)}, not {component} from every operand"
    whole = role(node)
    if whole in records:
        return "carry", f"from {whole}"
    if node.kind == "number" or (node.kind == "unary" and _strip(node.children[0]).kind == "number"):
        return "constant", text
    if node.kind == "binary" and node.value in EXPECTED:
        left, right = (role(child) for child in node.children)
        if left and right and (left in records or right in records):
            operation = EXPECTED[node.value]
            if left == right:
                return operation, f"uses {left} twice and no other operand"
            order = [*records, *scalars]
            in_order = left in records and (right in scalars or order.index(left) < order.index(right))
            if not in_order and operation not in _FLIPPED:
                return "other", f"operands reversed: {right} is taken from or divided into {left}"
            return operation, None
    return "other", None


def _exclusive(left: FieldAssignment, right: FieldAssignment) -> bool:
    mine = dict(left.branches)
    return any(mine.get(construct, branch) != branch for construct, branch in right.branches)


def _covers(items: list[tuple[tuple[int, int], ...]], constructs: dict[int, _Construct]) -> bool:
    """Whether assignments on these branches leave no path without one."""
    if any(not branches for branches in items):
        return True
    grouped: dict[int, dict[int, list[tuple[tuple[int, int], ...]]]] = defaultdict(lambda: defaultdict(list))
    for branches in items:
        (construct, branch), *rest = branches
        grouped[construct][branch].append(tuple(rest))
    return any(
        constructs[construct].exhaustive
        and all(branch in taken and _covers(taken[branch], constructs)
                for branch in range(constructs[construct].branch + 1))
        for construct, taken in grouped.items())


def _spelled(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def function_effects(index: SourceIndex, name: str) -> FunctionEffects | None:
    """What an operator function does to every field of the record it returns.

    ``None`` when ``name`` is not bound to an operator, or the facts hold no
    operators at all; ``index.operators`` tells the two apart.
    """
    facts = index.operators
    function = facts.functions.get(name.strip().lower()) if facts else None
    if facts is None or function is None:
        return None
    bound = facts.interfaces_of(function.name)
    effects = FunctionEffects(
        function=function, operators=list(dict.fromkeys(item.operator for item in bound)),
        interfaces=[f"{item.file}:{item.line}" for item in bound],
        record=facts.types.get(function.result_type or ""))
    if function.unsupported:
        effects.notes.append(f"Its signature was not read: {function.unsupported}.")
    if effects.record is None or function.result is None:
        effects.notes.append("It does not return an indexed record, so there are no fields to compare.")
        return effects

    result = function.result
    records = [argument for argument, kind in function.arguments if "%" in kind]
    scalars = [argument for argument, kind in function.arguments if kind and "%" not in kind]
    fields = {item.name.lower(): FieldEffect(item.name, f"{effects.record.file}:{item.line}", item.initial)
              for item in effects.record.components}
    whole: list[FieldAssignment] = []
    constructs: dict[int, _Construct] = {}
    stack: list[_Construct] = []
    loops: list[str] = []
    unfollowed: str | None = None

    for line, statement in function.body:
        text = _LABEL.sub("", statement)
        marker = _classify(text)
        kind = marker[0] if marker else None
        branches = tuple((item.ident, item.branch) for item in stack)
        if kind in ("if", "select case"):
            stack.append(_Construct(len(constructs), kind, 0 if kind == "if" else -1))
            constructs[stack[-1].ident] = stack[-1]
            continue
        if kind in ("else if", "else", "case", "case default"):
            if not stack:
                unfollowed = f"the branches at line {line} do not balance"
                break
            stack[-1].branch += 1
            stack[-1].exhaustive |= kind in ("else", "case default")
            continue
        if kind in ("end if", "end select"):
            if not stack:
                unfollowed = f"the branches at line {line} do not balance"
                break
            stack.pop()
            continue
        if kind == "do":
            loops.append(text)
            continue
        if kind == "end do":
            if loops:
                loops.pop()
            continue
        if kind in ("unresolved", "unsupported"):
            unfollowed = f"the control flow at line {line} is not followed"
            break
        if kind == "logical if":
            opening = _IF.match(text)
            close = _closing(text, opening.end() - 1) if opening else None
            if close is None:
                continue
            text = text[close + 1:].strip()
            guard = _Construct(len(constructs), kind)
            constructs[guard.ident] = guard
            branches += ((guard.ident, 0),)
        assigned = _assignment(text)
        if assigned is None:
            if re.match(r"^(?:return|continue|exit|cycle|stop|goto|go\s+to)\b", text, re.IGNORECASE):
                if not re.match(r"^continue\b", text, re.IGNORECASE) and (branches or loops):
                    unfollowed = f"line {line} can leave the function or loop early"
                    break
            elif re.search(rf"\b{re.escape(result)}\b", text, re.IGNORECASE) and \
                    not re.match(r"^(?:allocate|write|print)\b", text, re.IGNORECASE):
                unfollowed = f"line {line} may set the result another way: {text}"
            continue
        target, _, expression = assigned
        path = (field_path(target) or "").split("%")
        if path[0] != result:
            continue
        if len(path) == 1:
            whole.append(FieldAssignment(line, statement, "other", None, branches, tuple(loops)))
            continue
        effect = fields.get(path[1])
        if effect is None:
            continue
        operation, detail = _operation(expression, path[1], records, scalars, result)
        if len(path) > 2:
            operation, detail = "other", f"sets only part of {path[1]}"
        effect.assignments.append(FieldAssignment(line, statement, operation, detail, branches, tuple(loops)))

    if unfollowed:
        effects.notes.append(f"Some fields may be set in a way this does not follow: {unfollowed}.")
    for effect in fields.values():
        paths = [item.branches for item in effect.assignments]
        if effect.assignments:
            effect.status = "assigned" if _covers(paths + [item.branches for item in whole], constructs) \
                else "conditional"
        elif whole:
            effect.status = "whole_record"
        elif unfollowed:
            effect.status = "unknown"
    effects.fields = list(fields.values())
    _find(effects, scalars)
    return effects


def _evidence(effects: FunctionEffects, items: Iterable[FieldAssignment]) -> list[dict[str, str]]:
    return [{"at": f"{effects.function.file}:{item.line}", "statement": item.statement} for item in items]


def _find(effects: FunctionEffects, scalars: list[str]) -> None:
    expected = EXPECTED.get(effects.operators[0]) if len(effects.operators) == 1 else None
    symbol = effects.operators[0] if effects.operators else "?"
    for effect in effects.fields:
        name = effect.name

        def found(kind: str, message: str, items: Iterable[FieldAssignment] = ()) -> None:
            effects.findings.append(Finding(kind, name, message, _evidence(effects, items) or [
                {"at": effect.declared_at, "statement": f"declaration of {name}"}]))

        if effect.status in ("missing", "conditional"):
            kept = (f"the result keeps its declared default ({effect.initial})" if effect.initial is not None
                    else "it has no declared default, so its value is undefined")
            if effect.status == "missing":
                found("missing_assignment", f"Nothing assigns {name} to the result; {kept}.")
            else:
                found("conditional_assignment", f"{name} is not assigned on every path; where it is not, {kept}.",
                      effect.assignments)
        repeats: list[FieldAssignment] = []
        for position, item in enumerate(effect.assignments):
            for other in effect.assignments[position + 1:]:
                same_target = _spelled(item.statement).partition("=")[0] == _spelled(other.statement).partition("=")[0]
                if item.branches == other.branches and same_target and other.detail != "reads the result it is building":
                    repeats.extend(entry for entry in (item, other) if entry not in repeats)
        if repeats:
            identical = len({_spelled(item.statement) for item in repeats}) == 1
            found("repeated_assignment" if identical else "overwritten_assignment",
                  f"{name} is assigned {len(repeats)} times" + (
                      ", identically, so the repeat changes nothing by itself." if identical
                      else " with different expressions; only the last one counts."), repeats)
        for item in effect.assignments:
            if item.detail and item.detail.startswith("uses ") and ", not " in item.detail:
                found("other_field_used", f"{name} is computed from another field: it {item.detail}.", [item])
            elif item.detail and "twice" in item.detail:
                found("operand_repeated", f"{name} {item.detail}.", [item])
            elif item.detail and item.detail.startswith("operands reversed"):
                found("operands_reversed", f"{name}: {item.detail}.", [item])
            elif expected and item.operation in EXPECTED.values() and item.operation != expected:
                found("unexpected_operation",
                      f"{name} is combined by {item.operation}, in a function for operator ({symbol}).", [item])


# ----------------------------------------------------------------- call sites


def _location(index: SourceIndex, procedure: str, line: int) -> str:
    proc = index.procedure(procedure)
    return f"{proc.path if proc else procedure}:{line}"


def statement_at(index: SourceIndex, use: OperatorUse) -> str:
    """The statement an operator is in, or what the facts hold of it."""
    path = field_path(use.target) if use.target else None
    for item in index.writer_statements.get(path or "", ()):
        if item.line == use.line and item.procedure.lower() == use.procedure.lower():
            return item.raw
    found = index.read_statements.get(use.site)
    if found:
        return found
    expression = f"{use.left} {use.operator} {use.right}" if use.left else f"{use.operator} {use.right}"
    return f"{expression} (statement text needs the RHS sidecar)"


def _guards(index: SourceIndex, procedure: str, line: int) -> tuple[str, list[ContextRegion]]:
    status, regions, _ = index.context_at(procedure, line)
    return status, [item for item in regions if item.kind != "do"]


def _site_line(site: str) -> tuple[str, int]:
    procedure, _, line = site.rpartition(":")
    return procedure.lower(), int(line) if line.isdigit() else 0


_Element = list[tuple[str, "list[str] | None"]]


def _element(text: str) -> tuple[_Element, list[Node]] | None:
    """``b(i)%x`` as names with their subscripts as written, and the subscripts."""
    try:
        node = parse_expression(text)
    except ExpressionError:
        return None
    if node.kind != "reference":
        return None
    parts = [(name.lower(), None if arguments is None else [_spelled(text[item.start:item.end]) for item in arguments])
             for name, arguments in node.parts]
    return parts, [item for _, arguments in node.parts for item in arguments or ()]


def _replaces(assigned: _Element, record: _Element) -> bool:
    """Whether assigning ``assigned`` sets a whole field of this very element.

    No subscript where the record has one means every element.
    """
    *holder, (_, part) = assigned
    return part is None and len(holder) == len(record) and all(
        name == other and (mine is None or mine == theirs)
        for (name, mine), (other, theirs) in zip(holder, record))


def _another_element(assigned: _Element, record: _Element) -> bool:
    """Whether literal subscripts prove these are different elements."""
    return any(mine and theirs and len(mine) == len(theirs) and any(
        left.isdigit() and right.isdigit() and int(left) != int(right) for left, right in zip(mine, theirs))
        for (_, mine), (_, theirs) in zip(assigned, record))


def _without_subscripts(text: str) -> str:
    """Drop each bracket that stands before a ``%``: ``b(idx(i))%x`` as ``b%x``, added to the text itself."""
    bare, previous = text, None
    while bare != previous:
        previous, bare = bare, re.sub(r"\([^()]*\)(?=\s*%)|(?<=\()([^()]*)\([^()]*\)", r"\1", bare)
    return f"{text} ; {bare}"


def _spreads(function: OperatorFunction, name: str, roots: Iterable[str]) -> bool:
    """Whether a function may put field ``name`` of ``roots`` into another field."""
    names = "|".join(map(re.escape, roots))
    if function.unsupported or not function.result or not names:
        return True
    component = re.compile(rf"\b(?:{names})\b\s*%\s*{re.escape(name)}\b", re.IGNORECASE)
    whole = re.compile(rf"(?<!%)\b(?:{names})\b(?!\s*%)", re.IGNORECASE)
    for _, statement in function.body:
        text = _LABEL.sub("", statement)
        assigned = _assignment(text)
        path = field_path(assigned[0]) if assigned else None
        if component.search(_without_subscripts(text)) and (path or "").split("%")[:2] != [function.result.lower(), name.lower()]:
            return True
        read = assigned[2] if assigned else text
        if whole.search(read) and not (path == function.result.lower() and re.fullmatch(names, read, re.IGNORECASE)):
            return True
    return False


def _records(function: OperatorFunction) -> list[str]:
    return [*(name for name, kind in function.arguments if "%" in kind), *([function.result] if function.result else [])]


def _set_after(index: SourceIndex, use: OperatorUse, path: str, name: str) -> dict[str, Any] | None:
    """The caller's own assignment of a field after the operator.

    ``accounts`` is true only when the facts show that assignment replacing
    the operator's value before anything can use it: the same element, in the
    same branch and loop pass, with no read, call or branch in between.
    Otherwise ``why`` says what stands in the way. ``None`` when no later
    statement assigns the field, or only ones that name another element.
    """
    facts = index.operators
    assert facts is not None
    procedure, own = use.procedure.lower(), f"{path}%{name.lower()}"
    lines = sorted({line for owner, line in map(_site_line, index.writers_of(own))
                    if owner == procedure and line >= use.line})
    record = _element(use.target or "")
    written: dict[int, list[_Element | None]] = {line: [] for line in lines}
    for item in index.writer_statements.get(own, ()):
        if item.procedure.lower() == procedure and item.line in written:
            text = _LABEL.sub("", item.raw)
            opening = None if _assignment(text) else _IF.match(text)
            close = _closing(text, opening.end() - 1) if opening else None
            assigned = _assignment(text if close is None else text[close + 1:].strip())
            found = _element(assigned[0]) if assigned and assigned[1] == "=" else None
            written[item.line].append(found[0] if found else None)
    if record:
        lines = [line for line in lines if not written[line] or not all(
            item and _another_element(item, record[0]) for item in written[line])]
    if not lines:
        return None
    same = [line for line in lines if record and any(item and _replaces(item, record[0]) for item in written[line])]
    line = (same or lines)[0]

    def blocked(why: str) -> dict[str, Any]:
        return {"at": _location(index, use.procedure, line), "accounts": False, "why": why}

    def between(sites: Iterable[str]) -> list[int]:
        return sorted(at for owner, at in map(_site_line, sites) if owner == procedure and use.line < at <= line)

    # Later operators on the same element pass the field along in place, which
    # is harmless when their functions put it in no other field.
    in_place: set[int] = set()
    for at in between(index.writers_of(path)):
        steps = [entry for entry in facts.uses if entry.procedure.lower() == procedure and entry.line == at]
        if record and steps and all(
                (target := _element(entry.target or "")) and target[0] == record[0]
                and (function := facts.functions.get((entry.function or "").lower()))
                and not _spreads(function, name, _records(function)) for entry in steps):
            in_place.add(at)
    first: tuple[int, str] | None = None
    prefixes = path_prefixes(path)
    for item_path, items in index.reads.items():
        if item_path != own and item_path not in prefixes and not item_path.startswith(f"{own}%"):
            continue
        for item in items:
            if item.procedure.lower() != procedure or not use.line < item.line <= line:
                continue
            if item.line in in_place and (item_path, item.kind, item.detail) == (path, "assignment", path):
                continue
            verb = "output" if item.kind == "output" else "read"
            first = min(first or (item.line, verb), (item.line, verb))
    replaced = [at for prefix in path_prefixes(path) for at in between(index.writers_of(prefix)) if at not in in_place]
    if first and first[0] == line:
        return blocked("in a statement that also reads it, so the earlier value may carry on")
    if first and not (replaced and min(replaced) < first[0]):
        return blocked(f"after it is {first[1]} at {_location(index, use.procedure, first[0])}")
    if replaced:
        return blocked(f"after the record is replaced at {_location(index, use.procedure, min(replaced))}")
    if not same:
        return blocked("the index cannot show that it is the whole field of the same element")
    if line == use.line or len(split_statements(index.read_statements.get(use.site, ""))) > 1:
        return blocked("several statements share the operator's line")

    here, outer, _ = index.context_at(use.procedure, use.line)
    there, inner, _ = index.context_at(use.procedure, line)
    if here != "available" or there != "available":
        return blocked("the guards around it are not indexed")
    if [item for item in inner if item not in outer]:
        return blocked("under a narrower guard than the operator")
    # A one-line IF ends with its statement. Leaving any other branch or loop
    # may skip the assignment or change the element, and RETURN is not indexed.
    if [item for item in outer if item not in inner and item.kind != "logical if"]:
        return blocked("outside the branch or loop the operator is in")
    if any(use.line < item.line < line for item in index.contexts[procedure].regions):
        return blocked("after another branch or loop, which is not followed")

    texts = [(at, index.read_statements.get(f"{use.procedure}:{at}", "")) for at in range(use.line + 1, line + 1)]
    if any(between(proc.called_at) for proc in index.procedures.values()) or \
            any(re.match(r"(?:\d+\s+)?call\b", part, re.IGNORECASE) for _, text in texts for part in split_statements(text)):
        return blocked("after a call, which could use the value")
    assert record is not None
    fills = index._writer_paths().reads
    for node in (item for subscript in record[1] for item in _references(subscript)):
        names = _names(node)
        if node.parts[0][1] is not None and index.procedure(names[0]):
            return blocked("the element is chosen by a function call")
        for prefix in path_prefixes("%".join(names).lower()):
            if between(index.writers_of(prefix)) or between(entry[1] for entry in fills.get(prefix, ())):
                return blocked(f"after {prefix}, which selects the element, may have changed")

    function = facts.functions.get((use.function or "").lower())
    if function is None or _spreads(function, name, [function.result or ""]) or any(
            (outer_function := facts.functions.get((entry.function or "").lower())) is None
            or _spreads(outer_function, name, _records(outer_function))
            for entry in facts.uses
            if entry is not use and entry.procedure.lower() == procedure and entry.line == use.line):
        return blocked("the operator may already have put the value in another field")
    return {"at": _location(index, use.procedure, line), "accounts": True}


def _component_owner(index: SourceIndex, procedure: str, path: str) -> set[str] | None:
    """The types whose component a path like ``ch_d%ch_dep`` ends in.

    ``None`` when any step is not known: an undeclared root, or a type name two
    modules share, since the facts keep one of them.
    """
    root, *components = path.split("%")
    proc = index.procedure(procedure)
    own = [item for item in (*proc.arguments, *proc.locals) if item.name.lower() == root] if proc else []
    declared = own or index.module_variables_named(root)
    shared = {record.name.lower() for record in index.operators.types.values()  # type: ignore[union-attr]
              if (kept := index.derived_type(record.name)) and (kept.module or "").lower() != record.module.lower()}
    owners: set[str] = set()
    for item in declared:
        current: str | None = _type_name(item.vartype)
        for position, component in enumerate(components):
            derived = index.derived_type(current) if current and current not in shared else None
            part = next((field for field in derived.fields if field.name.lower() == component), None) \
                if derived else None
            if part is None:
                return None
            if position == len(components) - 1:
                owners.add(current or "")
            current = _type_name(part.vartype)
    return owners or None


def _never_set(index: SourceIndex, record: RecordType, component: str) -> bool:
    """Whether nothing can have set this component of this type.

    A component passed to a routine may be set there, and a constructor sets
    them all, so either one means it might have been.
    """
    assert index.operators is not None
    if not index.reads_indexed or not index.writer_statements or index.provenance.writers_missing:
        return False
    name, functions = component.lower(), set(index.operators.functions)
    initial = next((item.initial for item in record.components if item.name.lower() == name), None)
    if initial is None or not re.fullmatch(r"0*\.?0*(?:[ed][+-]?\d+)?", initial.strip(), re.IGNORECASE):
        return False
    constructor = re.compile(rf"\b{re.escape(record.name)}\s*\(", re.IGNORECASE)
    if any(constructor.search(item.raw) for items in index.writer_statements.values() for item in items):
        return False

    def sets(path: str, procedure: str) -> bool:
        parts = path.split("%")
        if name not in parts[1:] or procedure.lower() in functions:
            return False
        owners = _component_owner(index, procedure, "%".join(parts[:parts.index(name, 1) + 1]))
        return owners is None or record.name.lower() in owners

    return not (
        any(sets(path, _site_line(site)[0]) for path, sites in index.writers.items() for site in sites)
        or any(sets(path, _site_line(entry[1])[0])
               for path, entries in index._writer_paths().reads.items() for entry in entries)
        or any(sets(path, item.procedure) for path, items in index.reads.items() for item in items
               if item.kind in ("call_argument", "function_argument")))


def _deallocated(index: SourceIndex, use: OperatorUse, path: str) -> str | None:
    """Where the caller frees the record without reading it again."""
    assert index.operators is not None
    procedure = use.procedure.lower()
    freed = [item.line for item in index.operators.allocations
             if item.action == "deallocate" and item.procedure.lower() == procedure
             and item.line > use.line and field_path(item.variable) in path_prefixes(path)]
    if not freed or not index.reads_indexed:
        return None
    here, outer = _guards(index, use.procedure, use.line)
    there, inner = _guards(index, use.procedure, min(freed))
    if (here, there) != ("available", "available") or [item for item in inner if item not in outer]:
        return None
    prefixes = path_prefixes(path)
    read = any(item.procedure.lower() == procedure and use.line < item.line < min(freed)
               for name, items in index.reads.items()
               if name in prefixes or name.startswith(f"{path}%") for item in items)
    return None if read else _location(index, use.procedure, min(freed))


def assess(index: SourceIndex, effects: FunctionEffects, finding: Finding, use: OperatorUse) -> dict[str, Any]:
    """One finding at one call: which pile it belongs in, and why."""
    path = field_path(use.target) if use.target else None
    row: dict[str, Any] = {"at": _location(index, use.procedure, use.line), "procedure": use.procedure}

    def verdict(disposition: str, reason: str) -> dict[str, Any]:
        return {**row, "disposition": disposition, "reason": reason}

    if finding.kind == "repeated_assignment":
        missing = [item.name for item in effects.fields if item.status == "missing"]
        if missing:
            return verdict(NEEDS_REVIEW, "The repeat is harmless by itself, but the same function never assigns "
                                         f"{', '.join(missing)}.")
        return verdict(EXPLAINED, "Both assignments are the same and every field is assigned.")
    if path is None:
        return verdict(UNKNOWN, f"The result is used in a {use.role}, not assigned to a record.")
    later = _set_after(index, use, path, finding.field)
    if later and later["accounts"]:
        return verdict(EXPLAINED, f"The caller assigns {path}%{finding.field} itself at {later['at']}, "
                                  "replacing the same element before anything reads it.")
    freed = _deallocated(index, use, path)
    if freed:
        return verdict(EXPLAINED, f"{path} is deallocated at {freed} without being read again.")
    if finding.kind == "missing_assignment" and effects.record and \
            _never_set(index, effects.record, finding.field):
        return verdict(EXPLAINED, f"No indexed statement sets {finding.field} of a {effects.record.name}, or "
                                  "passes it to a routine that could, so it only ever holds its zero default.")
    if not index.reads_indexed:
        return verdict(UNKNOWN, "These facts carry no reads, so whether the record is output is not known.")
    own, prefixes = f"{path}%{finding.field.lower()}", path_prefixes(path)
    # The field's own reads first: they are the ones worth pointing at.
    reads = [item for item_path, items in sorted(index.reads.items(), key=lambda pair: not pair[0].startswith(own))
             if item_path in prefixes or item_path == own or item_path.startswith(f"{own}%")
             for item in items]
    outputs = [item for item in reads if item.kind == "output"]
    onward = [item for item in reads if item.kind != "output" and item.detail != path]
    if not outputs and not onward:
        return verdict(EXPLAINED, f"No indexed statement outputs {path} or passes it on.")
    if outputs:
        row["output_at"] = _location(index, outputs[0].procedure, outputs[0].line)
    if later:
        return verdict(UNKNOWN, f"The caller also assigns {path}%{finding.field} at {later['at']}, "
                                f"but {later['why']}.")
    if not outputs:
        return verdict(UNKNOWN, f"{path} is not output itself; it is read at "
                                f"{_location(index, onward[0].procedure, onward[0].line)}.")
    return verdict(NEEDS_REVIEW, f"{path} is output and nothing in {use.procedure} assigns the field "
                                 "between this operator and that output.")


# ------------------------------------------------------------------- payloads


def describe_use(index: SourceIndex, use: OperatorUse) -> str:
    """One operator in a few words, for a caller or writer row."""
    if use.resolved:
        proc = index.procedure(use.function or "")
        return f"operator ({use.operator}) calls {use.function}" + (f" ({proc.location})" if proc else "")
    possible = f"; possible: {', '.join(use.candidates)}" if use.candidates else ""
    return f"operator ({use.operator}) unresolved: {use.reason}{possible}"


def operators_at(index: SourceIndex, procedure: str, line: int, target: str | None = None) -> list[str]:
    """The record operators in one statement, resolved or explicitly not."""
    if index.operators is None:
        return []
    return list(dict.fromkeys(
        describe_use(index, use) for use in index.operators_by_site().get((procedure.lower(), line), ())
        if target is None or (use.target and field_path(use.target) == target)))


def call_site(index: SourceIndex, use: OperatorUse) -> str:
    return f"{_location(index, use.procedure, use.line)} ({use.procedure}) operator ({use.operator})"


def field_operations(index: SourceIndex, use: OperatorUse, name: str) -> dict[str, Any] | None:
    """What a resolved operator does to one field of its result."""
    effects = function_effects(index, use.function or "")
    effect = next((item for item in effects.fields if item.name.lower() == name.lower()), None) if effects else None
    if effects is None or effect is None:
        return None
    return {"function": effects.function.name, "field": effect.name, "status": effect.status,
            "assignments": [{**row, "operation": item.operation}
                            for row, item in zip(_evidence(effects, effect.assignments), effect.assignments)]}


def effects_json(index: SourceIndex, effects: FunctionEffects) -> dict[str, Any]:
    """One operator function: fields, findings, and each finding at each call."""
    function = effects.function
    assert index.operators is not None
    uses = index.operators.uses_of(function.name)
    possible = index.operators.possible_uses_of(function.name)
    counts: dict[str, int] = defaultdict(int)
    rows = []
    for effect in effects.fields:
        row: dict[str, Any] = {"field": effect.name, "status": effect.status, "operations": effect.operations}
        if effect.assignments:
            row["lines"] = [item.line for item in effect.assignments]
        details = list(dict.fromkeys(item.detail for item in effect.assignments if item.detail))
        if details:
            row["details"] = details
        if any(item.loops for item in effect.assignments):
            row["note"] = "assigned element by element in a loop; whether it reaches every element is not checked"
        rows.append(row)
        for operation in effect.operations or [effect.status]:
            counts[operation] += 1
    findings = []
    for finding in effects.findings:
        sites = [assess(index, effects, finding, use) for use in uses]
        if not sites:
            sites = [{"disposition": UNKNOWN if possible else EXPLAINED, "reason": (
                "Its only possible calls are unresolved." if possible
                else "No operator in the indexed source calls this function.")}]
        order = (NEEDS_REVIEW, UNKNOWN, EXPLAINED)
        findings.append({"kind": finding.kind, "field": finding.field, "message": finding.message,
                         "evidence": finding.evidence,
                         "disposition": min((site["disposition"] for site in sites), key=order.index),
                         "sites": sites})
    return {
        "function": function.name, "at": f"{function.file}:{function.line}-{function.end_line}",
        "operators": effects.operators, "interface_at": effects.interfaces,
        "arguments": [{"name": name, "type": kind} for name, kind in function.arguments],
        "result": {"name": function.result, "type": function.result_type},
        "field_count": len(effects.fields), "operation_counts": dict(sorted(counts.items())),
        "findings": findings, "fields": rows,
        "call_sites": [{"at": _location(index, use.procedure, use.line), "procedure": use.procedure,
                        "statement": statement_at(index, use)} for use in uses],
        "unresolved_possible_sites": [call_site(index, use) for use in possible],
        "notes": effects.notes,
    }


def procedure_operators(index: SourceIndex, procedure: str) -> list[dict[str, Any]]:
    """Every record operator a procedure applies, in source order."""
    if index.operators is None:
        return []
    rows = []
    cached: dict[str, FunctionEffects | None] = {}
    for use in index.operators.uses_in(procedure):
        row: dict[str, Any] = {
            "at": _location(index, use.procedure, use.line), "operator": use.operator,
            "left": use.left, "left_type": use.left_type, "right": use.right, "right_type": use.right_type,
            "target": use.target, "role": use.role, "status": "resolved" if use.resolved else "unresolved"}
        if use.resolved:
            name = use.function or ""
            if name not in cached:
                cached[name] = function_effects(index, name)
            effects = cached[name]
            row["function"] = name
            if effects and effects.findings:
                row["findings"] = [
                    f"{item.kind}: {item.field} ({assess(index, effects, item, use)['disposition']})"
                    for item in effects.findings]
        else:
            row["reason"], row["possible"] = use.reason, list(use.candidates)
        rows.append({key: value for key, value in row.items() if value is not None})
    return rows
