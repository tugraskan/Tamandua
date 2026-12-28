"""Set the changes a :class:`~tamandua.index.mass_balance_walk.Walk` found beside each other.

A *pair* is two statements that name the same flux. It is evidence that somebody
meant them to match, not proof that they do. A *finding* is a place where the
text leaves a balance open. Each says why it is only a candidate and which
values a run would have to show.

=========================  ==================================================
``no_budget_update``       a pool change whose flux no named budget posts
``budget_without_pool``    a budget posting whose flux no pool change uses
``bounded_change``         the pool change is limited, the posting is not
``conditions_differ``      a pair where one side runs under more conditions
``exit_between``           a guarded RETURN, CYCLE or EXIT between a pair
``repeated_entry``         one flux added twice to what may be one element, or posted
                           to one budget more often than the pool moves it
``repeated_in_loop``       a loop adds a flux that nothing in it changes
``reset_after_update``     a total set back to a literal after it was added to
``reset_each_pass``        a total set back at the start of every loop pass
``overwritten_each_pass``  a budget set, not summed, in a loop over the parts
``old_value_replaced``     a pool set or scaled, so the amount moved is unwritten
``clamped``                a pool held at a limit, which adds or removes mass
=========================  ==================================================
"""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from typing import Any, Iterable

from tamandua.index.build import field_path
from tamandua.index.compare import _guard, spelled
from tamandua.index.context import ContextRegion
from tamandua.index.follow import _EXTREMA, _relation
from tamandua.index.mass_balance_walk import (
    _DO_INDEX, Event, Flux, Order, Visit, Walk, covers, parse, paths_in, same_element,
)
from tamandua.index.pinned import Unverifiable
from tamandua.index.reads import _IF, _LABEL, _closing, split_top_level

EXCLUSIVE, PER_PASS, COMPATIBLE, UNKNOWN = "exclusive", "exclusive_in_one_pass", "compatible", "unknown"
MAX_COMPARED = 200_000
#: Additions listed for one reset; ``additions`` gives the full number.
MAX_ADDED = 10
_EQUAL = re.compile(r"^(.+?)(?:==|\.eq\.)([+-]?\d+)$", re.IGNORECASE)
_UNEQUAL = re.compile(r"^(.+?)(?:/=|\.ne\.)([+-]?\d+)$", re.IGNORECASE)

WHY = {
    "no_budget_update": "No statement followed here posts this flux to a named budget. It may be posted in another "
                        "form, summed first, or in a routine not followed.",
    "budget_without_pool": "The budget posts a flux that no followed change of the pool uses.",
    "bounded_change": "The pool change is limited by MAX or MIN but the budget posts the whole flux, so they differ "
                      "whenever the limit acts.",
    "conditions_differ": "One side runs under conditions or loops the other does not have, so one may happen alone.",
    "exit_between": "A guarded exit stands between the two, so the first can happen without the second.",
    "repeated_entry": "The same flux is added twice with nothing assigned to it in between.",
    "repeated_in_loop": "Nothing in the loop changes the flux, so every pass that runs adds the whole of it.",
    "reset_after_update": "The value is added to and later set back to a literal, so what was added may be lost.",
    "reset_each_pass": "The value is set back inside a loop that then adds to it, so only the last pass may remain.",
    "overwritten_each_pass": "The loop sets the budget instead of adding to it, so only the last pass that ran remains.",
    "old_value_replaced": "The pool is set or scaled, so the amount gained or lost is not written in the statement.",
    "clamped": "Holding the pool at a limit adds or removes mass whenever the limit acts.",
    "reset": "The pool is set to a literal, which discards what it held.",
}
#: Shown in this order: what is most specific first.
RANK = {name: number for number, name in enumerate((
    "reset_after_update", "reset_each_pass", "overwritten_each_pass", "repeated_entry", "repeated_in_loop", "exit_between", "bounded_change",
    "conditions_differ", "no_budget_update", "budget_without_pool", "old_value_replaced", "reset", "clamped"))}


def _conjuncts(text: str) -> list[str]:
    """``a .and. b`` as two tests; nothing where an ``.or.`` makes that untrue."""
    text = text.strip()
    while text.startswith("(") and _closing(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
    parts, depth, start = [], 0, 0
    lowered = text.lower()
    for position, char in enumerate(text):
        depth += (char == "(") - (char == ")")
        if depth == 0 and lowered.startswith((".or.", ".eqv.", ".neqv."), position):
            return []
        if depth == 0 and lowered.startswith(".and.", position):
            parts.append(text[start:position])
            start = position + 5
    parts.append(text[start:])
    return parts if len(parts) == 1 else [inner for part in parts for inner in _conjuncts(part)]


def _anywhere(key: str) -> str:
    """A flux without its visit numbers, so the same two lines make one row."""
    return re.sub(r"#v\d+", "", key)


def _amount(flux: Flux) -> Decimal:
    """How many times the flux is added; negative when it is taken away."""
    return -flux.coefficient if flux.sign == "-" else flux.coefficient


def _test(statement: str) -> str:
    text = _LABEL.sub("", re.sub(r"^\w+\s*:\s*(?=if)", "", statement))
    match = _IF.match(text)
    close = _closing(text, match.end() - 1) if match else None
    return text[match.end():close] if match and close is not None else ""


class Finder:
    def __init__(self, walk: Walk):
        self.walk, self.index = walk, walk.index
        self.compared = 0
        self._limits: dict[tuple[int, int], tuple[dict[str, tuple[frozenset | None, frozenset]], str | None]] = {}
        self.pairs: list[dict[str, Any]] = []
        self.transfers: list[dict[str, Any]] = []
        self.findings: list[dict[str, Any]] = []
        self._rows: dict[tuple, dict[str, Any]] = {}
        self._units: dict[tuple[str, str], str | None] = {}
        self._at = {event.order: event for event in walk.events}
        self._hosts: dict[str, set[str] | None] = {}

    # ------------------------------------------------ can both happen?

    def _values(self, visit: Visit, line: int) -> tuple[dict[str, tuple[frozenset | None, frozenset]], str | None]:
        """What integer switches must be for a statement to run, from its whole call chain."""
        key = visit.id, line
        if key in self._limits:
            return self._limits[key]
        limits = dict(self._values(visit.parent, visit.line)[0]) if visit.parent else {}
        conflict = self._values(visit.parent, visit.line)[1] if visit.parent else None

        def limit(text: str, wanted: Iterable[int], holds: bool, where: int) -> None:
            nonlocal conflict
            name = self.walk.canon(visit, text, where)
            parsed = parse(name)
            if parsed is None or "?" in name or any(True for path in paths_in(name)
                                                    for _ in self.walk.writes((path,), (), (float("inf"),))
                                                    if "@do" not in path):
                return
            allowed, barred = limits.get(name, (None, frozenset()))
            wanted = frozenset(wanted)
            if holds:
                allowed = wanted if allowed is None else allowed & wanted
            else:
                barred |= wanted
            limits[name] = allowed, barred
            if allowed is not None and not allowed - barred:
                conflict = conflict or f"{text.strip()} cannot have the value this call chain and this line both need"

        def tests(statement: str, holds: bool, where: int) -> None:
            parts = _conjuncts(_test(statement))
            if not holds and len(parts) != 1:
                return
            for part in parts:
                part = re.sub(r"\s+", "", part)
                for pattern, equal in ((_EQUAL, True), (_UNEQUAL, False)):
                    if match := pattern.match(part):
                        limit(match.group(1), (int(match.group(2)),), equal is holds, where)
                        break

        known, regions = self.walk.regions(visit, line)
        select: ContextRegion | None = None
        for region in regions if known else ():
            if region.kind in ("if", "logical if", "else if"):
                tests(region.statement, True, region.line)
            for prior in region.prior_tests_false:
                tests(prior.statement, False, region.line)
            if region.kind == "select case":
                select = region
            elif region.kind == "case" and select:
                values = split_top_level(re.sub(r"^[^(]*\(|\)[^)]*$", "", region.statement))
                if all(re.fullmatch(r"[+-]?\d+", item) for item in values):
                    subject = select.statement[select.statement.index("(") + 1:select.statement.rindex(")")]
                    limit(subject, map(int, values), True, region.line)
        self._limits[key] = limits, conflict
        return self._limits[key]

    def together(self, a: tuple[Visit, int], b: tuple[Visit, int]) -> tuple[str, str]:
        """Whether two statements can both run, as far as branches and switches show."""
        one, two = a[0].chain(a[1]), b[0].chain(b[1])
        for (visit, here), (other, there) in zip(one, two):
            if visit is not other:
                break
            (known, mine), (known_too, theirs) = self.walk.regions(visit, here), self.walk.regions(visit, there)
            if not (known and known_too):
                return UNKNOWN, f"The branches around {visit.scope.file}:{here} or :{there} are not known."
            shared = [item for item in mine if item in theirs]
            for x in mine:
                for y in theirs:
                    apart = x.line != y.line and (
                        any(item.line == y.line for item in x.prior_tests_false)
                        or any(item.line == x.line for item in y.prior_tests_false)
                        or (x.kind.startswith("case") and y.kind.startswith("case")
                            and self._select(mine, x) == self._select(theirs, y) is not None))
                    if apart:
                        looped = any(item.kind == "do" and item.body_start <= x.line <= item.body_end for item in shared)
                        above = any(self._in_loop(up, at) for up, at in one[:one.index((visit, here))])
                        text = f"They are in different branches ({visit.scope.file}:{x.line} and :{y.line})."
                        return (PER_PASS, f"{text} Another loop pass may take the other branch.") if looped or above else (
                            EXCLUSIVE, text)
            if here != there:
                break
        left, right = self._values(*a)[0], self._values(*b)[0]
        for name in left.keys() & right.keys():
            (allow, bar), (allow_too, bar_too) = left[name], right[name]
            if (allow is not None and not allow - bar_too) or (allow_too is not None and not allow_too - bar) or (
                    allow is not None and allow_too is not None and not allow & allow_too):
                return (PER_PASS if "@do" in name else EXCLUSIVE), f"They need different values of {name}."
        return COMPATIBLE, ""

    @staticmethod
    def _select(regions: list[ContextRegion], case: ContextRegion) -> int | None:
        around = [item.line for item in regions if item.kind == "select case" and item.body_start <= case.line
                  <= item.body_end]
        return around[-1] if around else None

    def _in_loop(self, visit: Visit, line: int) -> bool:
        return any(item.kind == "do" for item in self.walk.regions(visit, line)[1])

    def changed(self, paths: Iterable[str], a: Event, b: Event) -> tuple[list[str], list[str]]:
        """Assignments to ``paths`` between two events, and calls not followed that may make one."""
        first, last = sorted((a, b), key=lambda item: item.order)
        paths = tuple(paths)
        found = []
        for order, visit, line in self.walk.writes(paths, first.order, last.order):
            if order != first.order and EXCLUSIVE not in (
                    self.together((visit, line), (first.visit, first.line))[0],
                    self.together((visit, line), (last.visit, last.line))[0]):
                found.append(f"{visit.scope.file}:{line}")
        if any(_relation(first.path, path) for path in paths):
            found.append(first.at)
        return sorted(set(found)), self.walk.hidden_changes(paths, first.order, last.order)

    def element(self, a: Event, b: Event) -> str:
        """:func:`same_element`, less sure once a subscript was assigned in between."""
        answer = same_element(a.element, b.element)
        if answer == "unknown" or a.path != b.path:
            return answer  # a moved subscript cannot settle it
        names = self._subscripts(a) | self._subscripts(b)
        return same_element(a.element, b.element, {name for name in names if self._assigned(name, a, b)})

    def _assigned(self, name: str, a: Event, b: Event) -> bool:
        """:meth:`changed` for one name, stopping at the first assignment."""
        first, last = sorted((a, b), key=lambda item: item.order)
        return any(order != first.order and EXCLUSIVE not in (
            self.together((visit, line), (first.visit, first.line))[0],
            self.together((visit, line), (last.visit, last.line))[0])
            for order, visit, line in self.walk.writes((name,), first.order, last.order))

    # ------------------------------------------------------ what surrounds

    def around(self, event: Event) -> dict[str, tuple[str, Order]]:
        """Conditions and loops on an event from the root down, keyed by where they stand."""
        return {key: (f"{visit.scope.file}:{region.line} "
                      f"{region.statement if region.kind == 'do' else _guard(region)[1]}", (visit.id, region.line))
                for key, (visit, region) in self._guards(event.visit, event.line).items()}

    def _guards(self, visit: Visit, line: int) -> dict[str, tuple[Visit, ContextRegion]]:
        return {f"{at.id}:{region.line}:{region.kind}": (at, region) for at, where in visit.chain(line)
                for region in self.walk.regions(at, where)[1] if region.kind != "select case"}

    def unit(self, event: Event) -> str | None:
        """The unit the source documents for the target, if it does."""
        path = field_path(event.raw.update.target) or ""
        key = event.visit.name, path + (event.fluxes[0].component if event.fluxes else "")
        if key not in self._units:
            root, *parts = key[1].split("%")
            binding = self.walk.pinned.names.resolve(event.visit.scope, root)
            vartype, unit = binding.vartype, None
            if not parts:
                found = self.index.module_variable(binding.owner or "", binding.name) or next(
                    (item for item in (*event.visit.scope.proc.arguments, *event.visit.scope.proc.locals)
                     if item.name.lower() == root), None)
                unit = found.units if found else None
            for part in parts:
                name = re.search(r"\(\s*(\w+)\s*\)", vartype or "")
                record = self.index.derived_type(name.group(1)) if name else None
                found = next((item for item in record.fields if item.name.lower() == part), None) if record else None
                vartype, unit = (found.vartype, found.units) if found else (None, None)
            self._units[key] = unit
        return self._units[key]

    @staticmethod
    def units(mine: str | None, yours: str | None) -> str:
        if not mine or not yours:
            return "not documented"
        if spelled(mine) == spelled(yours):
            return "same"
        plain = [re.sub(r"\b(?:n|p|c|h2o)\b", "", item, flags=re.IGNORECASE) for item in (mine, yours)]
        return "same but for the substance named" if spelled(plain[0]) == spelled(plain[1]) else "differ"

    # ------------------------------------------------------------- output

    def side(self, event: Event, flux: Flux | None = None) -> dict[str, Any]:
        row = {"at": event.at, "visit": event.visit.id, "operation": event.operation,
               "statement": event.raw.update.item.text, "element": event.element, "unit": self.unit(event)}
        return {**row, "flux": flux.json()} if flux else row

    def _add(self, rows: list[dict[str, Any]], key: tuple, row: dict[str, Any], visits: tuple[int, ...]) -> dict[str, Any]:
        """One row per pair of statements, however many call sites reach them."""
        if key in self._rows:
            found = self._rows[key]
            found["occurrences"] += 1
            if len(found["also_in_visits"]) < 10:
                found["also_in_visits"].append(list(visits))
            return found
        self._rows[key] = {**row, "occurrences": 1, "also_in_visits": []}
        rows.append(self._rows[key])
        return self._rows[key]

    def finding(self, kind: str, events: list[tuple[str, Event, Flux | None]], **more: Any) -> None:
        watch = {}
        for _, event, flux in events:
            values = [event.raw.update.target, *([flux.text] if flux else [event.raw.update.expression])]
            values += [_test(region.statement) for region in self.walk.regions(event.visit, event.line)[1]
                       if region.kind in ("if", "logical if", "else if")]
            indices = {index.group(1) for region in self.walk.regions(event.visit, event.line)[1]
                       if region.kind == "do" and (index := _DO_INDEX.search(region.statement))}
            watch.setdefault(event.at, {
                "at": event.at, "procedure": event.visit.name, "when": "before and after the statement",
                "values": list(dict.fromkeys(filter(None, values))), "loop_indices": sorted(indices)})
        incomplete = bool(self.walk.cuts)
        self._add(self.findings, (kind, *((role, item.at, item.path) for role, item, _ in events)), {
            "kind": kind, "status": "candidate", "why": WHY[kind], **more,
            "statements": [{"role": role, **self.side(event, flux)} for role, event, flux in events],
            **({"walk_was_cut": True} if incomplete and kind in ("no_budget_update", "budget_without_pool") else {}),
            "inspect": list(watch.values())}, tuple(event.visit.id for _, event, _ in events))

    # ---------------------------------------------------------- the search

    def run(self) -> None:
        events = self.walk.events
        for event in events:
            event.unreachable = self._values(event.visit, event.line)[1]
            for leave in event.visit.body.leaves:
                if (leave.ordinal < event.raw.ordinal and leave.loop is None and leave.kind in ("return", "stop")
                        and not self.walk.regions(event.visit, leave.item.line)[1]
                        and self.walk.regions(event.visit, leave.item.line)[0]):
                    event.unreachable = f"{event.visit.scope.file}:{leave.item.line} leaves the routine first."
        live = [event for event in events if not event.unreachable]
        by_flux: dict[str, list[tuple[Event, Flux]]] = defaultdict(list)
        for event in live:
            for flux in event.fluxes:
                if flux.paths and not flux.key.startswith("?") and event.operation in ("add", "set"):
                    by_flux[flux.key].append((event, flux))
        self._compare(live, by_flux)
        self._posted_again(by_flux)
        self._resets(live)
        for event in live:
            if event.role and event.operation == "add":
                self._loops(event)
            if event.role == "budget" and event.operation == "set":
                self._overwritten(event)
            if event.role == "pool" and event.operation in ("set", "scale", "unresolved"):
                self.finding("old_value_replaced", [("pool", event, None)], operation=event.operation)
            elif event.role == "pool" and event.operation in ("clamp", "reset"):
                self.finding("clamped" if event.operation == "clamp" else "reset", [("pool", event, None)])
        # What is certain about the element, and not used before it is lost, comes first.
        self.findings.sort(key=lambda row: (RANK[row["kind"]], row.get("same_element", "same") != "same",
                                            bool(row.get("read_since_last_addition") or row.get("read_later_in_pass"))))
        self.pairs.sort(key=lambda row: (row["basis"] not in ("same_flux", "budget_is_the_flux"),
                                         row["basis"] == "shared_variables"))

    def _spend(self) -> bool:
        self.compared += 1
        if self.compared == MAX_COMPARED:
            self.walk.cuts["comparisons"] += 1
            self.walk.gap("comparisons", f"Stopped after {MAX_COMPARED:,} comparisons of statements; pairs may be missing.")
        return self.compared < MAX_COMPARED

    def _compare(self, live: list[Event], by_flux: dict[str, list[tuple[Event, Flux]]]) -> None:
        budgets = [event for event in live if event.role == "budget"]
        wanted = [item for item in self.walk.tracked if item.role == "budget"]
        open_pools = []
        for pool in live:
            if pool.role != "pool" or pool.operation != "add":
                continue
            for flux in pool.fluxes:
                if not flux.paths:
                    continue
                exact, moved = False, []
                for other, theirs in by_flux.get(flux.key, ()):
                    if other is pool or not self._spend():
                        continue
                    if other.role == "budget":
                        exact |= self._pair(pool, flux, other, theirs, "same_flux")
                    elif other.operation == "add":
                        if other.path == pool.path and other.order > pool.order:
                            self._repeat(pool, flux, other, theirs)
                        if theirs.sign != flux.sign and self._linked(pool, flux, other):
                            moved.append((other, theirs))
                for item in wanted:  # `pool = pool - q` where `q` is itself the budget
                    if any(_relation(path, item.path) in ("same", "component") for path in flux.paths) and len(
                            flux.key.split("*")) == 1:
                        for other in budgets:
                            if other.path == next(iter(flux.paths & {other.path}), None) and other.order < pool.order:
                                exact |= self._pair(pool, flux, other, None, "budget_is_the_flux")
                if not exact:
                    inside = sorted({event.at for event, _ in moved if event.path == pool.path})
                    open_pools.append((pool, flux, inside))
                if moved:
                    self._transfer(pool, flux, moved)
        for pool, flux, inside in open_pools if wanted else ():
            related = []
            for other in budgets:
                if other.operation not in ("add", "set") or not self._spend():
                    continue
                shared = sorted(set().union(*(item.paths for item in other.fluxes), set()) & flux.paths
                                - {pool.path, *self._subscripts(pool), *self._subscripts(other)})
                if shared and other.visit is pool.visit and self._able(pool, other):
                    related.append(other.at)
                    self._pair_row(pool, flux, other, None, "shared_variables", shared_variables=shared)
            self.finding("no_budget_update", [("pool", pool, flux)], related_budget_updates=sorted(set(related)),
                         budgets=[item.asked for item in wanted],
                         **({"moves_within_pool": inside} if inside else {}))
        matched = {(row["budget"]["at"], row["budget"].get("flux", {}).get("means")) for row in self.pairs
                   if row["basis"] == "same_flux"}
        leaves = {item.path for item in wanted if not item.is_record}
        for event in budgets:
            for flux in event.fluxes if event.operation == "add" and event.path in leaves else ():
                if flux.paths and (event.at, flux.key) not in matched:
                    self.finding("budget_without_pool", [("budget", event, flux)])

    def _subscripts(self, event: Event) -> set[str]:
        parsed = parse(event.element)
        return {path for text in parsed[1] for path in paths_in(text.split(":", 1)[1])} if parsed else set()

    def _able(self, a: Event, b: Event) -> bool:
        return self.together((a.visit, a.line), (b.visit, b.line))[0] != EXCLUSIVE

    def _linked(self, a: Event, flux: Flux, b: Event) -> bool:
        return self._able(a, b) and not self.changed(flux.paths, a, b)[0]

    def _pair_row(self, pool: Event, flux: Flux, other: Event, theirs: Flux | None, basis: str,
                  **more: Any) -> dict[str, Any]:
        state, why = self.together((pool.visit, pool.line), (other.visit, other.line))
        mine, yours = self.unit(pool), self.unit(other)
        return self._add(self.pairs, ("pair", basis, pool.at, _anywhere(flux.key), other.at, theirs.text if theirs else ""), {
            "basis": basis, "evidence": "written side by side; not proof of conservation",
            "pool": self.side(pool, flux), "budget": self.side(other, theirs), "both_can_run": state,
            **({"note": why} if why else {}),
            "units": self.units(mine, yours), **more}, (pool.visit.id, other.visit.id))

    def _pair(self, pool: Event, flux: Flux, budget: Event, theirs: Flux | None, basis: str) -> bool:
        """Record a pool change and a budget line with one flux. ``True`` when they really share it."""
        if self.together((pool.visit, pool.line), (budget.visit, budget.line))[0] in (EXCLUSIVE, PER_PASS):
            return False
        # The assignment that sets the budget may itself be the flux.
        changed, hidden = self.changed(flux.paths, pool, budget) if theirs else self.changed(flux.paths, budget, pool)
        if theirs is None:
            changed = [at for at in changed if at != budget.at]
        if changed:
            if theirs and pool.visit is budget.visit:
                self._pair_row(pool, flux, budget, theirs, "same_text_but_changed_between", changed_at=changed)
            return False
        extra = {"may_change_in": hidden} if hidden else {}
        coefficients = theirs is None or flux.coefficient == theirs.coefficient
        if not coefficients:
            extra["coefficients_differ"] = [str(flux.coefficient), str(theirs.coefficient)]
        self._pair_row(pool, flux, budget, theirs, basis, **extra)
        events = [("pool", pool, flux), ("budget", budget, theirs)]
        bound, limited = pool.raw.update.change.bounded_by, budget.raw.update.change.bounded_by
        if bound and not limited:
            capped = self._capped(pool, flux)
            self.finding("bounded_change", events, limit=bound, **({
                "weaker_because": f"{capped} already limits the flux by the pool."} if capped else {}))
        self._conditions(pool, flux, budget, events)
        self._exits(pool, budget, events)
        return True

    def _capped(self, pool: Event, flux: Flux) -> str | None:
        """An earlier ``flux = min(flux, pool)`` that the pool has not changed since."""
        for event in reversed([item for item in self.walk.events if item.visit is pool.visit
                               and item.order < pool.order and item.path in flux.paths]):
            expression = event.raw.update.expression
            if _EXTREMA.match(expression) and "min" in expression[:5].lower() and pool.element in self.walk.canon(
                    event.visit, expression, event.line) and not self.changed((pool.path,), event, pool)[0]:
                return event.at
            return None
        return None

    def _conditions(self, pool: Event, flux: Flux, budget: Event, events: list) -> None:
        mine, theirs = self.around(pool), self.around(budget)
        only_pool = [text for key, (text, _) in mine.items() if key not in theirs]
        only_budget = [text for key, (text, _) in theirs.items() if key not in mine]
        if not (only_pool or only_budget):
            return
        if events[1][2] is None and any(  # each branch sets the flux in its own way
                item.path == budget.path and item is not budget and item.order < pool.order and item.operation != "add"
                and self.together((item.visit, item.line), (budget.visit, budget.line))[0] in (EXCLUSIVE, PER_PASS)
                for item in self.walk.events):
            return
        zero, since = self._zeroed(pool, flux, budget, whole_budget=events[1][2] is None)
        if zero and not since:
            self._add(self.pairs, ("pair", "same_flux", pool.at, _anywhere(flux.key), budget.at, events[1][2].text if events[1][2] else ""), {},
                      (pool.visit.id, budget.visit.id))["zero_when_skipped"] = zero.at
            return
        self.finding("conditions_differ", events, only_around_pool=only_pool, only_around_budget=only_budget,
                     **({"zeroed_at": zero.at, "may_change_after_zero": since[:MAX_ADDED]} if zero else {}))

    def _zeroed(self, pool: Event, flux: Flux, budget: Event, whole_budget: bool) -> tuple[Event | None, list[str]]:
        """The last ``flux = 0`` before both lines, and what may undo it while one of them is skipped.

        With nothing to undo it, the line that still runs moves 0 whenever the other
        does not, so the missing side is harmless.
        """
        mine, theirs = self._guards(pool.visit, pool.line), self._guards(budget.visit, budget.line)
        shared, first = mine.keys() & theirs.keys(), min(pool.order, budget.order)
        if any(key.endswith(":do") for key in mine.keys() ^ theirs.keys()):
            return None, []
        zero = next((event for event in reversed(self.walk.events) if event.order < first and self._is_zero(event)
                     and covers(event.element, flux.key)
                     and self._guards(event.visit, event.line).keys() == shared), None)
        if zero is None:
            return None, []
        # An index matters only when the zero went to that one element, not to the whole array.
        paths = {parse(flux.key)[0], *self._subscripts(zero)}
        since: set[str] = set()
        for runs, skipped in ((budget, mine), (pool, theirs)):
            extra = {key: skipped[key] for key in skipped.keys() - shared}
            if not extra:
                continue
            # When the budget is itself the flux, what its own statement sets counts too.
            last = (*budget.order, 0) if whole_budget and runs is budget else runs.order
            writes = [(order, visit, line, "") for order, visit, line in self.walk.writes(paths, zero.order, last)]
            for order, visit, line, callee in [*writes, *self._unseen(paths, zero.order, last)]:
                if not (self._keeps_zero(order, flux) or self._implies(visit, line, extra) or self.together(
                        (visit, line), (runs.visit, runs.line))[0] in (EXCLUSIVE, PER_PASS)):
                    since.add(f"{visit.scope.file}:{line}" + (f" ({callee})" if callee else ""))
        return zero, sorted(since)

    @staticmethod
    def _is_zero(event: Event) -> bool:
        return event.operation in ("reset", "clamp") and event.raw.update.expression.strip("0.") == ""

    def _keeps_zero(self, order: Order, flux: Flux) -> bool:
        """Whether a write leaves a zero flux at zero: ``q = 0.`` or ``q = q * x``."""
        event = self._at.get(order)
        parsed = parse(flux.key)
        return bool(event and parsed and event.path == parsed[0] and (self._is_zero(event) or event.operation == "scale"))

    def _unseen(self, paths: Iterable[str], first: Order, last: Order) -> list[tuple[Order, Visit, int, str]]:
        """Calls between two places that were not followed or not settled and may assign one of ``paths``."""
        paths = tuple(paths)
        found = [(order, visit, item.line, callee) for order, visit, item, callee in self.walk.unresolved
                 if first < order < last and any(_relation(name, path) for path in paths for name in paths_in(
                     self.walk.canon(visit, item.text, item.line)))]
        for order, visit, line, callee in (*self.walk.unfollowed, *(
                (order, visit, item.line, callee) for order, visit, item, callee in self.walk.unresolved)):
            if not first < order < last:
                continue
            below = self.walk.closure(callee)
            for path in paths:
                name, _, holder = path.split("%")[0].partition("#v")
                if holder:  # a local: only a routine contained in its owner can reach it
                    owner = self.walk.visits[int(holder)].name.lower()
                    changes = any(site.rpartition(":")[0].lower() in self._contained(owner, below)
                                  for key, sites in self.index.writers.items()
                                  if key.split("%")[0] == name.split("@")[0] for site in sites)
                else:
                    changes = bool(below & self.walk.changers(path))
                if changes:
                    found.append((order, visit, line, callee))
                    break
        return found

    def _contained(self, owner: str, names: Iterable[str]) -> set[str]:
        """Those of ``names`` that stand inside ``owner``, or whose place is not settled."""
        found = set()
        for name in names:
            if name not in self._hosts:
                try:
                    self._hosts[name] = {host.name.lower() for host in self.walk.pinned.scope(name).hosts}
                except Unverifiable:
                    self._hosts[name] = None
            if self._hosts[name] is None or owner in self._hosts[name]:
                found.add(name)
        return found

    def _implies(self, visit: Visit, line: int, needed: dict[str, tuple[Visit, ContextRegion]]) -> bool:
        """Whether a line runs only when every ``needed`` branch is taken too."""
        around = self._guards(visit, line)
        known = {text: place for at, region in around.values() if region.kind in ("if", "logical if", "else if")
                 for text, place in self._parts(at, region)}
        for key, (at, region) in needed.items():
            if key in around:
                continue
            if region.kind not in ("if", "logical if"):
                return False
            for text, place in self._parts(at, region):
                if text not in known or "?" in text:
                    return False
                names, (low, high) = paths_in(text), sorted((place, known[text]))
                if any(True for _ in self.walk.writes(names, low, high)) or self._unseen(names, low, high):
                    return False
        return True

    def _parts(self, visit: Visit, region: ContextRegion) -> list[tuple[str, Order]]:
        """The tests a branch needs, each with where it is made."""
        test = _test(region.statement)
        place = (*visit.prefix, visit.body.first.get(region.line, 0))
        return [(self.walk.canon(visit, part, region.line), place) for part in _conjuncts(test) or [test]]

    def _exits(self, a: Event, b: Event, events: list) -> None:
        first, last = sorted((a, b), key=lambda item: item.order)
        for (visit, here), (other, there) in zip(first.visit.chain(first.line), last.visit.chain(last.line)):
            if visit is not other:
                return
            if here == there:
                continue
            low, high = visit.body.first.get(here, 0), visit.body.first.get(there, 0)
            found = [leave for leave in visit.body.leaves if low < leave.ordinal < high
                     and (leave.loop is None or leave.loop[0] <= there <= leave.loop[1])
                     and self.together((visit, leave.item.line), (visit, here))[0] != EXCLUSIVE]
            if found:
                self.finding("exit_between", events, exits=[
                    {"at": f"{visit.scope.file}:{leave.item.line}", "statement": leave.item.text} for leave in found])
            return

    def _repeat(self, a: Event, flux: Flux, b: Event, theirs: Flux) -> None:
        if theirs.sign != flux.sign or theirs.coefficient != flux.coefficient:
            return
        element = self.element(a, b)
        state, note = self.together((a.visit, a.line), (b.visit, b.line))
        if element == "different" or state in (EXCLUSIVE, PER_PASS) or self.changed(flux.paths, a, b)[0]:
            return
        self.finding("repeated_entry", [("first", a, flux), ("second", b, theirs)], same_element=element,
                     **({"note": note} if note else {}))

    def _posted_again(self, by_flux: dict[str, list[tuple[Event, Flux]]]) -> None:
        """One flux posted to one budget element more often than a followed pool change moves it.

        Two posts are right when two layers lose the flux, or when each posts a
        part, so the posts are counted against the pool and not only compared.
        """
        for rows in by_flux.values():
            adds = [row for row in rows if row[0].operation == "add"]
            posts = [row for row in adds if row[0].role == "budget"]
            moves = [row for row in adds if row[0].role != "budget"]
            if not any(event.role == "pool" for event, _ in moves):
                continue
            for number, (last, flux) in enumerate(posts):
                earlier, undone = [], Decimal(0)
                for event, item in posts[:number]:
                    if event.path != last.path or not self._spend() or not self._same_value(event, flux, last) or (
                            self.element(event, last) == "different" or self._erased(event, last)):
                        continue
                    if _amount(item) * _amount(flux) > 0:
                        earlier.append((event, item))
                    else:
                        undone += abs(item.coefficient)
                earlier = self._jointly(earlier, [last])
                if not earlier:
                    continue
                group = [event for event, _ in earlier] + [last]
                moved = self._moved(moves, flux, group)
                posted = sum((abs(item.coefficient) for _, item in earlier), abs(flux.coefficient)) - undone
                if moved is None or posted <= moved:
                    continue
                states = {self.element(event, last) for event in group[:-1]}
                hidden = self.walk.hidden_changes((*flux.paths, last.path), group[0].order, last.order)
                shown = [("first" if place == 0 else "also", *row) for place, row in enumerate(earlier[:MAX_ADDED])]
                self.finding("repeated_entry", [*shown, ("second", last, flux)],
                             same_element="same" if states == {"same"} else "unknown", repeats="budget",
                             times_posted=str(posted), times_moved=str(moved),
                             **({"may_change_in": hidden} if hidden else {}))

    def _same_value(self, a: Event, flux: Flux, b: Event) -> bool:
        """Whether both can run in one pass with the flux unchanged between them."""
        return self.together((a.visit, a.line), (b.visit, b.line))[0] in (COMPATIBLE, UNKNOWN) and not self.changed(
            flux.paths, a, b)[0]

    def _jointly(self, rows: list[tuple[Event, Flux]], fixed: list[Event]) -> list[tuple[Event, Flux]]:
        """Rows that can all run together with ``fixed``, largest first, in text order."""
        chosen: list[tuple[Event, Flux]] = []
        for event, flux in sorted(rows, key=lambda row: -abs(row[1].coefficient)):
            if all(self.together((event.visit, event.line), (other.visit, other.line))[0] in (COMPATIBLE, UNKNOWN)
                   for other in (*fixed, *(item for item, _ in chosen))):
                chosen.append((event, flux))
        return sorted(chosen, key=lambda row: row[0].order)

    def _moved(self, moves: list[tuple[Event, Flux]], flux: Flux, posts: list[Event]) -> Decimal | None:
        """How many times the flux enters or leaves beside ``posts``; ``None`` when that is not shown.

        Other variables moving the same way as the pool count too: a budget may
        stand for both. A move in a loop the posts are not in runs an unknown number of times.
        """
        near = [row for row in moves if self._spend() and self._same_value(row[0], flux, posts[-1])]
        ways = {_amount(item) > 0 for event, item in near if event.role == "pool"}
        near = [row for row in near if (_amount(row[1]) > 0) in ways]
        loops = [{key for key in self._guards(event.visit, event.line) if key.endswith(":do")}
                 for event in (*posts, *(event for event, _ in near))]
        if not ways or not set().union(*loops[len(posts):]) <= set().union(*loops[:len(posts)]):
            return None
        return max(sum((abs(item.coefficient) for _, item in self._jointly(
            [row for row in near if (_amount(row[1]) > 0) is way], posts)), Decimal(0)) for way in ways)

    def _erased(self, first: Event, last: Event) -> bool:
        """Whether the budget is surely set anew between two posts, so the first no longer counts."""
        around = self._guards(last.visit, last.line).keys()
        return any(first.order < event.order < last.order and event.role == "budget" and not event.unreachable
                   and event.operation in ("set", "reset") and covers(event.element, last.element)
                   and self._guards(event.visit, event.line).keys() <= around
                   and not any(self._assigned(name, event, last) for name in self._subscripts(last))
                   for event in self.walk.events)

    def _transfer(self, pool: Event, flux: Flux, moved: list[tuple[Event, Flux]]) -> None:
        self._add(self.transfers, ("transfer", _anywhere(flux.key), *sorted({pool.at, *(event.at for event, _ in moved)})), {
            "flux": flux.key, "status": "candidate",
            "why": "The same flux leaves one variable and enters another. A copy kept for output looks the same.",
            "from" if flux.sign == "-" else "to": [self.side(pool, flux)],
            "to" if flux.sign == "-" else "from": [self.side(event, item) for event, item in moved[:20]],
            "coefficients": {"pool": str(flux.coefficient), "others": [str(item.coefficient) for _, item in moved[:20]]},
            **({"omitted": len(moved) - 20} if len(moved) > 20 else {})}, (pool.visit.id,))

    def _loop_spans(self, visit: Visit, line: int) -> list[tuple[ContextRegion, Order, Order]]:
        """Each loop around a line, with the first and last places of its body."""
        spans = []
        for region in self.walk.regions(visit, line)[1]:
            if region.kind == "do":
                inside = [number for at, number in visit.body.first.items() if region.body_start <= at <= region.body_end]
                if inside:
                    spans.append((region, (*visit.prefix, min(inside)), (*visit.prefix, max(inside), 2)))
        return spans

    def _varies(self, text: str, visit: Visit, region: ContextRegion, low: Order, high: Order) -> bool:
        """Whether anything in a canonical text changes from one pass of a loop to the next."""
        index = _DO_INDEX.search(region.statement)
        names = paths_in(text)
        if index and (name := self.walk.name(visit, index.group(1), region.body_start)) and any(
                _relation(path, name) for path in names):
            return True
        return any(True for _ in self.walk.writes(names, low, high)) or bool(self.walk.hidden_changes(names, low, high))

    def _single_pass(self, event: Event, visit: Visit, region: ContextRegion) -> bool:
        """``if (k == n)`` around the statement: the loop reaches it at most once."""
        index = _DO_INDEX.search(region.statement)
        if index is None:
            return False
        name = self.walk.name(visit, index.group(1), region.body_start)
        for here, line in event.visit.chain(event.line):
            for guard in self.walk.regions(here, line)[1]:
                if guard.kind in ("if", "logical if", "else if"):
                    for part in _conjuncts(_test(guard.statement)):
                        sides = re.split(r"==|\.eq\.", self.walk.canon(here, part, guard.line))
                        if len(sides) == 2 and name in sides:
                            return True
        return False

    def _loops(self, event: Event) -> None:
        for visit, line in event.visit.chain(event.line):
            for region, low, high in self._loop_spans(visit, line):
                for flux in event.fluxes:
                    if not flux.paths or flux.key.startswith("?") or self._varies(flux.key, visit, region, low, high):
                        continue
                    if self._single_pass(event, visit, region):
                        continue
                    # An index of a loop further in runs over the same elements again on each pass.
                    names = {name for name in self._subscripts(event) if f"@do{region.line}#v{visit.id}" in name
                             or "@do" not in name}
                    spread = any(self._varies(name, visit, region, low, high) for name in names)
                    self.finding("repeated_in_loop", [(event.role or "pool", event, flux)],
                                 loop=f"{visit.scope.file}:{region.line} {region.statement}",
                                 each_pass="changes the subscript, so each element gets the whole flux" if spread else
                                 "comes back to the same element or elements",
                                 exits_in_loop=[f"{visit.scope.file}:{leave.item.line}" for leave in visit.body.leaves
                                                if leave.loop is None or leave.loop == (region.body_start, region.body_end)
                                                if region.body_start <= leave.item.line <= region.body_end])

    def _overwritten(self, event: Event) -> None:
        for visit, line in reversed(event.visit.chain(event.line)):
            for region, low, high in reversed(self._loop_spans(visit, line)):
                if (any(self._varies(name, visit, region, low, high) for name in self._subscripts(event))
                        or not any(self._varies(flux.key, visit, region, low, high) for flux in event.fluxes)
                        or self._single_pass(event, visit, region)):
                    continue
                if any(low < order < high and order != event.order and _relation(path, event.path)
                       for order, _, _, path, _ in self.walk.reads):
                    continue  # used inside the pass, so it is a value for that pass
                self.finding("overwritten_each_pass", [("budget", event, None)],
                             loop=f"{visit.scope.file}:{region.line} {region.statement}")
                return

    def _resets(self, live: list[Event]) -> None:
        groups: dict[str, list[Event]] = defaultdict(list)
        for event in live:
            if event.role and event.operation in ("add", "reset", "set"):
                groups[event.path].append(event)
        for path, rows in groups.items():
            reads = [row for row in self.walk.reads if _relation(row[3], path)]
            for number, reset in enumerate(rows):
                if reset.operation != "reset":
                    continue
                added: list[tuple[Event, str]] = []
                for earlier in reversed(rows[:number]):
                    if not self._spend():
                        return
                    element, state = self.element(earlier, reset), self.together(
                        (earlier.visit, earlier.line), (reset.visit, reset.line))[0]
                    if element == "different" or state == EXCLUSIVE or (state == PER_PASS and element == "same"):
                        continue
                    if earlier.operation == "add":  # every addition since the last reset goes with this one
                        if all(item.at != earlier.at for item, _ in added):
                            added.append((earlier, element))
                    elif not self._skippable(earlier, reset):
                        break
                if added:
                    last = max(item.order for item, _ in added)
                    between = sorted({f"{visit.scope.file}:{line}" for order, visit, line, _, _ in reads
                                      if last < order < reset.order
                                      and not any(item.visit is visit and item.line == line for item in rows)})
                    states = {state for _, state in added}
                    added.sort(key=lambda item: item[1] != "same")
                    self.finding("reset_after_update", [("reset", reset, None), *(
                        ("added", item, None) for item, _ in added[:MAX_ADDED])],
                        same_element="same" if states == {"same"} else "unknown" if states == {"unknown"} else "some",
                        additions=len(added), read_since_last_addition=between[:MAX_ADDED],
                        not_followed_between=sum(last < order < reset.order for order, *_ in self.walk.unfollowed))
                for later in rows[number + 1:]:
                    if later.operation != "add" or not self._able(reset, later) or self.element(
                            reset, later) == "different" or not self._spend():
                        continue
                    self._each_pass(reset, later, reads)

    def _skippable(self, earlier: Event, reset: Event) -> bool:
        """Whether an earlier reset may be skipped, so additions before it still count."""
        return not self.around(earlier).keys() <= self.around(reset).keys()

    def _each_pass(self, reset: Event, later: Event, reads: list) -> None:
        after = {id(visit): line for visit, line in later.visit.chain(later.line)}
        for visit, line in reset.visit.chain(reset.line):
            if id(visit) not in after:
                return
            for region, low, high in self._loop_spans(visit, line):
                if not region.body_start <= after[id(visit)] <= region.body_end:
                    continue
                parsed = parse(reset.element)
                subscripts = "(" + ")(".join(text.split(":", 1)[1] for text in parsed[1]) + ")" if parsed else ""
                if self._varies(subscripts, visit, region, low, high):
                    continue
                used = sorted({f"{at.scope.file}:{where}" for order, at, where, _, _ in reads
                               if later.order < order < high})
                self.finding("reset_each_pass", [("reset", reset, None), ("added", later, None)],
                             loop=f"{visit.scope.file}:{region.line} {region.statement}", read_later_in_pass=used)
