"""Follow one parameter or one pool across one call.

Given a routine and either one of its arguments (``dummy``) or a variable in its
callers (``variable``), :func:`follow_call` shows

``inside``   what the value is called in the routine: an ``argument``, a module
             variable ``shared`` with the caller, or one only the routine sees
             (``module``)
``calls``    every call site and what each passes, by position or keyword
``updates``  statements in the routine that assign the followed value
``carried``  statements that compute something else from it
``other_uses`` tests, subscripts, output and calls that read it
``pairs``    a pool update set beside another update, and why
``unpaired`` updates of a pool or a named budget with nothing beside them
``onward``   calls that take the value further, which are not followed

A pair is a *candidate*. It says two statements share a term, not that a
balance closes: signs, units, areas and time steps are for a run to settle.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from tamandua.index.build import SourceIndex, _is_scalar, field_path, read_targets
from tamandua.index.claims import Reference, _check_name, call_sites
from tamandua.index.compare import spelled
from tamandua.index.names import ARGUMENT, LOCAL, MODULE_VARIABLE, UNDECLARED, Binding
from tamandua.index.pinned import DEFAULT_LIMIT, PinnedSource, Scope as Procedure, Unverifiable, paged, pin
from tamandua.index.reads import (
    _DIMENSION, _IF, _KEYWORD, _LABEL, _NAME, _NUMBER, LogicalStatement, Scope, _assignment, _closing, _designator,
    _scan, _skip_literal, split_top_level,
)

REPORTED, UNCERTAIN = "reported", "uncertain"
SECTIONS = ("calls", "updates", "carried", "other_uses", "pairs", "unpaired", "onward", "gaps")

LIMITS = [
    "One call deep and static. Which call, branch or loop pass ran is not known.",
    "A pair is a candidate: two statements that share a term. It is not a closed balance.",
    "Terms are compared as text. The sign is the one written; the value may itself be negative.",
    "`set_between` looks at line order in the routine, not at the order loops run them in.",
    "Subscripts are kept in the statements but not compared between caller and routine.",
    "A module variable is followed only where the routine imports or hosts it and its components exist.",
    "Pointers, EQUIVALENCE, COMMON and two arguments naming one variable are not resolved.",
    "Units, areas and time steps are not checked.",
]
_EXTREMA = re.compile(r"^(?:[ad]?max[01]?|[ad]?min[01]?)\s*\(", re.IGNORECASE)


# --------------------------------------------------------------- expressions

@dataclass(frozen=True)
class Term:
    sign: str
    text: str
    paths: frozenset[str] = frozenset()

    @property
    def key(self) -> str:
        return spelled(self.text)


def names_in(index: SourceIndex, scope: Procedure) -> Scope:
    """Which names are variables in a routine, so ``max(a, b)`` is not read as an array."""
    own = {item.name.lower(): item for proc in (*scope.hosts, scope.proc) for item in (*proc.arguments, *proc.locals)}
    # `real :: k_rg` then `dimension k_rg(4,3)`: an array after all.
    arrays = {_designator(part, 0).path for item in scope.statements if (match := _DIMENSION.match(item.text))
              for part in split_top_level(match.group(1)) if _NAME.match(part)}
    return Scope(frozenset({*own, *(name for _, name in index.module_variables)}), frozenset(index.procedures),
                 frozenset(name for name, item in own.items() if _is_scalar(item)) - arrays)


def variables(text: str, names: Scope) -> frozenset[str]:
    """Field paths of the values in an expression, not those only in subscripts."""
    found: list = []
    _scan(text, names, "value", None, found)
    return frozenset(path for path, kind, _ in found if kind != "index")


def terms(text: str, names: Scope) -> list[Term]:
    """The parts of a sum, each with its sign, split outside brackets."""
    found: list[Term] = []
    sign, start, position, depth = "+", 0, 0, 0

    def close(end: int) -> None:
        part = text[start:end].strip()
        if part:
            found.append(Term(sign, part, variables(part, names)))

    while position < len(text):
        char = text[position]
        if char in "'\"":
            position = _skip_literal(text, position)
            continue
        number = _NUMBER.match(text, position) if (char.isdigit() or char == ".") and not (
            position and (text[position - 1].isalnum() or text[position - 1] == "_")) else None
        if number:
            position = number.end()
            continue
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif char in "+-" and depth == 0 and not text[start:position].rstrip().endswith(("*", "/", "=")):
            close(position)
            sign, start = char, position + 1
        position += 1
    close(len(text))
    return found


@dataclass(frozen=True)
class Change:
    """What one assignment does to its target."""

    #: ``accumulates``: target = target + ...; ``sets``: the old value is not
    #: used; ``unresolved``: the old value is used some other way.
    operation: str
    terms: tuple[Term, ...]
    bounded_by: str | None = None

    def json(self) -> dict[str, Any]:
        row: dict[str, Any] = {"operation": self.operation,
                               "terms": [{"sign": item.sign, "term": item.text} for item in self.terms]}
        if self.bounded_by:
            row["bounded_by"] = self.bounded_by
        return row


def change(target: str, expression: str, names: Scope) -> Change:
    own, parts = spelled(target), terms(expression, names)
    mine = [item for item in parts if item.key == own]
    if len(mine) == 1 and mine[0].sign == "+":
        rest = tuple(item for item in parts if item is not mine[0])
        if not any(field_path(target) in item.paths for item in rest):
            return Change("accumulates", rest)
    limit = _EXTREMA.match(expression)
    if limit and _closing(expression, limit.end() - 1) == len(expression.rstrip()) - 1:
        for part in split_top_level(expression[limit.end():expression.rstrip().rindex(")")]):
            inner = change(target, part, names)
            if inner.operation == "accumulates" and inner.terms:
                return Change("accumulates", inner.terms, expression)
    return Change("unresolved" if field_path(target) in variables(expression, names) else "sets", tuple(parts))


# --------------------------------------------------------------- the routine

@dataclass(frozen=True)
class Update:
    item: LogicalStatement
    target: str
    path: str
    expression: str
    change: Change


def _updates(scope: Procedure, names: Scope) -> list[Update]:
    """Every assignment in a routine, those behind a one-line ``if`` included."""
    found = []
    for item in scope.statements:
        text = _LABEL.sub("", item.text)
        guard = _IF.match(text)
        if guard and not _assignment(text):
            close = _closing(text, guard.end() - 1)
            text = text[close + 1:].strip() if close is not None else ""
        assigned = _assignment(text)
        if assigned is None or assigned[1] != "=" or not assigned[2]:
            continue
        target, _, expression = assigned
        path = _designator(target, 0).path
        found.append(Update(item, target, path, expression, change(target, expression, names)))
    return found


def _within(path: str, whole: str) -> bool:
    return path == whole or path.startswith(f"{whole}%")


def _relation(path: str, followed: str) -> str | None:
    if path == followed:
        return "same"
    if _within(path, followed):
        return "component"
    return "containing_record" if _within(followed, path) else None


# -------------------------------------------------------------- the call site

def _arguments(proc: Any, reference: Reference) -> tuple[list[dict[str, Any]], list[str]]:
    """Each argument with the dummy it fills, and what does not add up."""
    dummies = {item.name.lower(): item for item in proc.arguments}
    order, rows, problems, keyword_seen = list(dummies), [], [], False
    for number, actual in enumerate(split_top_level(reference.arguments), 1):
        keyword = _KEYWORD.match(actual)
        name = keyword.group(1).lower() if keyword else order[number - 1] if number <= len(order) else None
        if keyword:
            keyword_seen, actual = True, actual[keyword.end():].strip()
        elif keyword_seen:
            problems.append(f"argument {number} follows a keyword argument without one")
            name = None
        if name not in dummies:
            problems.append(f"argument {number} (`{actual}`) matches no argument of {proc.name}")
            continue
        if any(row["dummy"].lower() == name for row in rows):
            problems.append(f"{name} is passed twice")
        declared = dummies[name]
        intent = re.search(r"\bintent\s*\(\s*(in\s*out|in|out)\s*\)", declared.declaration or "", re.IGNORECASE)
        rows.append({"dummy": declared.name, "actual": actual, "by": "keyword" if keyword else "position",
                     "position": number, "intent": re.sub(r"\s+", "", intent.group(1)).lower() if intent else None})
    return rows, problems


def _carries(actual: str, variable: str, names: Scope) -> tuple[str, str] | None:
    """How an argument carries ``variable``, and its path beneath the dummy."""
    whole = field_path(actual)
    if whole is not None:
        relation = _relation(whole, variable)
        if relation == "containing_record":
            return relation, variable[len(whole):]
        return (relation, "") if relation else None
    return ("in_expression", "") if any(_relation(path, variable) for path in variables(actual, names)) else None


@dataclass(frozen=True)
class Followed:
    """The followed variable as one caller knows it."""

    binding: Binding
    #: ``known``, ``missing`` or ``unknown``: whether its components exist.
    component: str
    #: Its paths inside the routine, reached without being passed.
    shared: tuple[str, ...] = ()
    gaps: tuple[dict[str, Any], ...] = ()


def _followed(pinned: PinnedSource, outer: Procedure, scope: Procedure, path: str) -> Followed:
    """What ``path`` is in a caller, and whether the routine sees that same variable.

    One declaration of a name in the tree is not evidence that a routine can
    see it. Both routines must reach the same module variable, and its
    components must exist.
    """
    root, *parts = path.split("%")
    names, where = pinned.names, outer.proc.name
    binding = names.resolve(outer, root)

    def gap(kind: str, message: str) -> dict[str, Any]:
        return {"gap": kind, "caller": where, "message": message, "bound_to": binding.json()}

    if binding.kind == UNDECLARED:
        return Followed(binding, "unknown", gaps=(gap("not_visible", f"{root} is not visible in {where}."),))
    if binding.kind not in (MODULE_VARIABLE, LOCAL, ARGUMENT):
        return Followed(binding, "unknown", gaps=(gap(
            "shared_variable", f"What {root} is in {where} is not settled: {binding.describe()}."),))
    component, why = names.component(binding, parts)
    if component == "missing":
        return Followed(binding, component, gaps=(gap("component", f"{path} does not exist in {where}: {why}."),))
    if binding.kind != MODULE_VARIABLE:
        return Followed(binding, component)
    # An unresolved name in the routine might be the variable. That is a gap, not a route.
    here = names.names_of(scope, binding)
    if component == "unknown":
        return Followed(binding, component, gaps=(gap(
            "shared_variable", f"{path} is not followed as a module variable: {why}."),) if here else ())
    inside = names.resolve(scope, binding.name)
    doubt = () if here or inside.kind in (UNDECLARED, MODULE_VARIABLE, LOCAL, ARGUMENT) else ({
        "gap": "shared_variable", "caller": where, "bound_to": inside.json(),
        "message": f"Whether {scope.proc.name} sees {root} is not settled: {inside.describe()}."},)
    return Followed(binding, component, tuple("%".join((name, *parts)) for name in here), doubt)


def _own_view(pinned: PinnedSource, scope: Procedure, path: str) -> bool:
    """Whether ``path`` is a module variable the routine itself sees, components included."""
    root, *parts = path.split("%")
    binding = pinned.names.resolve(scope, root)
    return binding.kind == MODULE_VARIABLE and pinned.names.component(binding, parts)[0] == "known"


# -------------------------------------------------------------------- pairs

def _pairs(pools: list[Update], every: list[Update], budgets: list[str], followed: set[str],
           at: Callable[[Update], dict[str, Any]]) -> list[dict[str, Any]]:
    """Pool updates beside the statements they share a term with, budgets first.

    Sharing only variables is weaker, so it counts for a named budget alone and
    only through a variable other than the one followed, which all of them use.
    """
    rows = []
    seen: set[frozenset[int]] = set()
    for pool in pools:
        flux = {item.key: item for item in pool.change.terms if item.paths}
        for other in every:
            if other is pool or other.path == pool.path:
                continue
            budget = any(_within(other.path, name) for name in budgets)
            theirs = {item.key: item for item in other.change.terms if item.paths}
            shared = [key for key in flux if key in theirs]
            itself = [key for key, item in flux.items() if key == spelled(other.target)]
            names = sorted(set().union(*(item.paths for item in flux.values()), set())
                           & set().union(*(item.paths for item in theirs.values()), set()))
            names = [name for name in names if name not in followed] if not (shared or itself) else names
            if itself:
                # `pool = pool + flux` where the other statement is what sets `flux`.
                if not budget:
                    continue
                basis, terms_ = "budget_is_the_term", itself
            elif shared and (budget or pool.change.operation == other.change.operation == "accumulates"):
                basis, terms_ = "same_term", shared
            elif budget and names:
                basis, terms_ = "same_variables", []
            else:
                continue
            if frozenset((id(pool), id(other))) in seen:
                continue
            seen.add(frozenset((id(pool), id(other))))
            first, last = sorted((pool.item.line, other.item.line))
            used = set(names) if not terms_ else set().union(*(flux[key].paths for key in terms_))
            between = sorted({item.item.line for item in every if item is not pool and item is not other
                              and first < item.item.line < last and item.path in used})
            here, there = at(pool), at(other)
            rows.append({
                "role": "budget" if budget else "other_update", "basis": basis,
                "pool": {"at": here["at"], "target": pool.target, "operation": pool.change.operation},
                "other": {"at": there["at"], "target": other.target, "operation": other.change.operation},
                "shared_terms": [{"term": flux[key].text, "pool_sign": flux[key].sign,
                                  "other_sign": theirs[key].sign if key in theirs else None} for key in terms_],
                "shared_variables": names if basis == "same_variables" else [],
                "same_guards": here["guards"] == there["guards"] if None not in (here["guards"], there["guards"])
                else None,
                "set_between": between})
    rank = {"budget_is_the_term": 0, "same_term": 0, "same_variables": 1}
    return sorted(rows, key=lambda row: (row["role"] != "budget", rank[row["basis"]], row["same_guards"] is not True))


# -------------------------------------------------------------------- report

def follow_call(index: SourceIndex, source: PinnedSource | Path | str | None, callee: str, *,
                dummy: str = "", variable: str = "", caller: str = "", budgets: tuple[str, ...] = (),
                section: str = "", offset: int = 0, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Follow ``dummy`` of ``callee``, or ``variable`` of its callers, across one call."""
    callee = _check_name("callee", callee)
    if bool(dummy) == bool(variable):
        raise ValueError("pass either dummy or variable")
    followed = _check_name("dummy", dummy).lower() if dummy else field_path(variable)
    if followed is None:
        raise ValueError("variable must be a Fortran name or component path")
    wanted = [field_path(name) or "" for name in budgets]
    if not all(wanted):
        raise ValueError("budget must be a Fortran name or component path")
    head = {"callee": callee, "followed": {"dummy" if dummy else "variable": followed}, "caller": caller or None,
            "budgets": wanted}
    tail = {"pin": pin(index), "limits": LIMITS}
    try:
        pinned = PinnedSource.open(index, source)
        if not index.reads_indexed:
            raise Unverifiable("facts_without_reads", "These facts carry no reads; the RHS sidecar is missing.")
        scope = pinned.scope(callee)
        if dummy and followed not in {item.name.lower() for item in scope.proc.arguments}:
            raise Unverifiable("unknown_argument", f"{scope.proc.name} has no argument {followed}.",
                               arguments=[item.name for item in scope.proc.arguments])
        names = sorted({site.rpartition(":")[0] for site in scope.proc.called_at}, key=str.casefold)
        if caller:
            names = [pinned.scope(_check_name("caller", caller)).proc.name]
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, **problem.json(), **tail}

    gaps: list[dict[str, Any]] = [{"gap": "balance", "message": "Whether anything balances needs a run: one HRU, one "
                                   "period. Ask Investigator."}]
    if index.provenance.writers_missing:
        gaps.append({"gap": "old_facts", "message": f"These facts omit {index.provenance.writers_missing}. Rebuild them "
                     "with swatplus-build."})
    calls: list[dict[str, Any]] = []
    #: What the followed value is called inside the routine.
    inside: dict[str, set[str]] = {}
    refused: list[dict[str, Any]] = []
    meant: dict[tuple, str] = {}
    two_names = False
    for name in names:
        try:
            outer = pinned.scope(name)
        except Unverifiable as problem:
            gaps.append({"gap": "caller", **problem.json()})
            continue
        try:
            found = call_sites(pinned, outer, callee)
        except Unverifiable as problem:
            gaps.append({"gap": "caller", **problem.json()})
            continue
        if found.refusal:
            refused.append({**found.refusal, "statements": [
                {"at": f"{outer.file}:{item.line}", "statement": item.text} for item in found.withheld]})
            gaps.append({"gap": "caller", **refused[-1]})
            continue
        sites, disputed = found.sites, found.disputed
        if disputed:
            gaps.append({"gap": "caller", "message": "The parser and the text disagree on calls here.",
                         "lines": disputed})
        outer_names = names_in(index, outer)
        view = _followed(pinned, outer, scope, followed) if variable and sites else None
        shared = view.shared if view else ()
        if view:
            gaps.extend(view.gaps)
            if view.binding.kind == MODULE_VARIABLE:
                meant.setdefault(view.binding.key, name)
            for path in shared:
                inside.setdefault(path, set()).add("shared")
            if view.binding.kind == UNDECLARED and _own_view(pinned, scope, followed):
                # The caller cannot name it, so nothing is shared with this call.
                inside.setdefault(followed, set()).add("module")
        for site in sites:
            for number, reference in enumerate(site.references, 1):
                rows, problems = _arguments(scope.proc, reference)
                carried = []
                for row in rows:
                    if dummy:
                        how = ("same", "") if row["dummy"].lower() == followed else None
                    else:
                        how = _carries(row["actual"], followed, outer_names) if view.component != "missing" else None
                    if how is None:
                        continue
                    row = {**row, **({} if dummy else {"relation": how[0]}),
                           "renamed": (field_path(row["actual"]) or "").split("%")[-1] != row["dummy"].lower(),
                           "can_change_actual": field_path(row["actual"]) is not None and row["intent"] != "in"}
                    carried.append(row)
                    inside.setdefault(row["dummy"].lower() + how[1], set()).add("argument")
                entry = {**pinned.evidence(outer, site.statement), "carried_by": carried,
                         "shared": bool(shared)}
                two_names = two_names or bool(shared and carried)
                if len(site.references) > 1:
                    entry["call_in_statement"] = number
                if dummy and not carried:
                    entry["not_passed"] = True
                if problems:
                    entry["problems"] = problems
                    gaps.append({"gap": "arguments", "at": site.at, "message": "; ".join(problems)})
                calls.append(entry)
    if refused and not calls:
        first = refused[0]
        return {**head, "status": UNCERTAIN, **first, "refused_callers": len(refused), **tail}
    if len(meant) > 1:
        return {**head, "status": UNCERTAIN, "reason": "several_variables", "message": f"{followed} is not the same "
                "module variable in every caller. Name one caller.", "callers": sorted(meant.values()), **tail}
    if two_names:
        gaps.append({"gap": "two_names", "message": f"The routine reaches {followed} both as an argument and as a "
                     "module variable. A change under one name may show under the other."})
    if not calls:
        gaps.append({"gap": "caller", "message": f"No call to {scope.proc.name} was found"
                     f"{f' in {names[0]}' if caller else ''}."})
    if renamed := pinned.other_names(callee):
        gaps.append({"gap": "other_names", "message": f"{scope.proc.name} can be called by another name. Such calls are "
                     "not listed.", "statements": renamed})
    if variable and not names and _own_view(pinned, scope, followed):
        inside.setdefault(followed, set()).add("module")
    if variable and calls and not inside:
        gaps.append({"gap": "path", "message": f"{followed} is not passed to {scope.proc.name}, and is not shown "
                     "to be a module variable both routines see."})

    own_names = names_in(index, scope)
    every = _updates(scope, own_names)
    evidence: dict[int, dict[str, Any]] = {}

    def shown(update: Update) -> dict[str, Any]:
        return {"target": update.target, **update.change.json(), **pinned.evidence(scope, update.item)}

    def at(update: Update) -> dict[str, Any]:
        if id(update) not in evidence:
            around = pinned.site(scope, update.item)
            evidence[id(update)] = {"at": f"{scope.file}:{update.item.line}",
                                    "guards": around.guards if around.known else None}
        return evidence[id(update)]

    updates, carried_rows, pools, unresolved = [], [], [], set()
    for update in every:
        relation = next(filter(None, (_relation(update.path, name) for name in inside)), None)
        read = variables(update.expression, own_names)
        uses = {name for name in inside if any(_relation(path, name) for path in read)}
        if relation:
            updates.append({"relation": relation, **shown(update)})
            pools.append(update)
        elif uses:
            carried_rows.append({"from": sorted(uses), **shown(update)})
            if update.change.operation == "accumulates":
                pools.append(update)
        if (relation or uses) and update.change.operation == "unresolved":
            unresolved.add(update.item.line)
    if unresolved:
        gaps.append({"gap": "operation", "message": "The old value is used in a way that is not a plain sum.",
                     "lines": sorted(unresolved)})
    for uses in index.io_by_file.values():
        for use in uses:
            if use.op == "read" and use.procedure.lower() == scope.proc.name.lower() and any(
                    _relation(path, name) for item in use.fields for path in read_targets(item) for name in inside):
                gaps.append({"gap": "read_from_file", "at": f"{scope.file}:{use.line}", "file": use.file,
                             "message": "The followed value is also filled by a READ."})
    # A budget line may itself use the followed value; it is not its own pool.
    pools = [item for item in pools if not any(_within(item.path, name) for name in wanted)]
    for name in wanted:
        root, *parts = name.split("%")
        binding = pinned.names.resolve(scope, root)
        why = (binding.describe() if binding.kind not in (MODULE_VARIABLE, LOCAL, ARGUMENT) else
               next((why for state, why in [pinned.names.component(binding, parts)] if state == "missing"), None))
        if why:
            gaps.append({"gap": "budget", "message": f"{name} is not a variable known in {scope.proc.name}: {why}."})
    pairs = _pairs(pools, every, wanted, set(inside), at)
    unpaired: list[dict[str, Any]] = []
    if wanted:
        paired = {(row[side]["at"], row[side]["target"]) for row in pairs if row["role"] == "budget"
                  for side in ("pool", "other")}
        for update in every:
            side = ("budget" if any(_within(update.path, name) for name in wanted) else
                    "pool" if update in pools else None)
            if side and (at(update)["at"], update.target) not in paired:
                unpaired.append({"side": side, "at": at(update)["at"], "target": update.target,
                                 "operation": update.change.operation})

    assigned = {row["at"] for row in (*updates, *carried_rows)}
    found = {(read.line, read.kind, read.detail) for path, reads in index.reads.items()
             if any(_relation(path, name) for name in inside) for read in reads
             if read.procedure.lower() == scope.proc.name.lower()}
    other_uses = [{"kind": kind, "detail": detail, **pinned.evidence(scope, item)}
                  for line, kind, detail in sorted(found, key=lambda row: (row[0], row[1], row[2] or ""))
                  if f"{scope.file}:{line}" not in assigned
                  for item in scope.statements if item.line == line]
    onward = _onward(pinned, scope, inside, gaps)
    sections = {"calls": calls, "updates": updates, "carried": carried_rows, "other_uses": other_uses,
                "pairs": pairs, "unpaired": unpaired,
                "onward": onward, "gaps": gaps}
    return {**head, "status": REPORTED, "callee": scope.proc.name, "defined_at": f"{scope.file}:{scope.start}",
            "inside": [{"path": path, "through": sorted(ways)} for path, ways in sorted(inside.items())],
            **paged(sections, section, offset, limit),
            "pointers": {"investigator": {
                "question": "Does the change match the budget for one HRU and period?",
                "source_commit": index.provenance.source_commit,
                "source_fingerprint": index.provenance.source_fingerprint,
                "procedure": scope.proc.name, "watch": sorted({at(item)["at"] for item in pools}, key=_place)}}, **tail}


def _place(at: str) -> tuple[str, int]:
    file, _, line = at.rpartition(":")
    return file, int(line)


def _onward(pinned: PinnedSource, scope: Procedure, inside: dict[str, set[str]],
            gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The next calls that may use or change the value. Named, not followed."""
    index, rows = pinned.index, []
    names = names_in(index, scope)
    for name in index.callees_of(scope.proc.name):
        try:
            target = pinned.scope(name)
            found = call_sites(pinned, scope, name)
        except Unverifiable as problem:
            gaps.append({"gap": "onward", "callee": name, **problem.json()})
            continue
        if found.withheld:
            gaps.append({"gap": "onward", "callee": name, **found.refusal,
                         "lines": [f"{scope.file}:{item.line}" for item in found.withheld]})
        if not found.sites:
            continue
        shares = sorted(path for path, ways in inside.items() if ways & {"shared", "module"} and any(
            _touches(index, target.proc.name, there) for there in _followed(pinned, scope, target, path).shared))
        for site in found.sites:
            passed = [row["dummy"] for reference in site.references
                      for row in _arguments(target.proc, reference)[0]
                      if any(_carries(row["actual"], path, names) for path in inside)]
            if passed or shares:
                rows.append({**site.json(), "callee": target.proc.name, "as_arguments": passed, "shares": shares})
    return rows


def _touches(index: SourceIndex, procedure: str, path: str) -> bool:
    wanted = procedure.lower()
    paths = [key for table in (index.writers, index.reads) for key in table if _relation(key, path)]
    sites = [site for key in paths for site in index.writers.get(key, ())]
    sites += [read.site for key in paths for read in index.reads.get(key, ())]
    return any(site.rpartition(":")[0].lower() == wanted for site in sites)
