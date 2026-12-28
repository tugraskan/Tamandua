"""Follow a water, nitrogen, phosphorus or carbon pool through several routines.

    python -m tamandua.index.mass_balance hru_control --pool soil1%mn%no3 --budget hnb_d \\
        --only rsd_decomp --only nut_nminrl --facts swatplus-facts.json --source swatplus

:func:`mass_balance` starts at one routine, follows its calls wherever the pool
or a named budget can be reached, and reports

``calls``     each call site followed, as its own visit, and how it carries the pool
``changes``   every statement that adds to, takes from, resets or limits the pool or a budget
``pairs``     a pool change beside a budget line with the same flux
``transfers`` the same flux leaving one variable and entering another
``findings``  places the text leaves the balance open, and what to look at in a run
``gaps``      what was not followed or not settled

It reads the source only. **Nothing here shows that mass is conserved, or that
it is not.** Every finding is a candidate for a run to settle. Exit status 0
means there is an answer, ``uncertain`` included; 2 means the request was wrong.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from tamandua.index.build import IndexError_, SourceIndex, field_path
from tamandua.index.claims import _check_name
from tamandua.index.layouts_cli import _load
from tamandua.index.mass_balance_find import Finder
from tamandua.index.mass_balance_walk import Bounds, Event, Tracked, Walk
from tamandua.index.names import ARGUMENT, LOCAL, MODULE_VARIABLE, UNDECLARED
from tamandua.index.operator_effects import field_operations, operators_at
from tamandua.index.pinned import DEFAULT_LIMIT, PinnedSource, Scope, Unverifiable, paged, pin

SECTIONS = ("calls", "changes", "pairs", "transfers", "findings", "gaps")
REPORTED, UNCERTAIN = "reported", "uncertain"
DEFAULT_BYTES, MIN_BYTES, MAX_BYTES = 200_000, 10_000, 5_000_000

LIMITS = [
    "Static source only. Which calls, branches and loop passes ran, and with what values, is not known.",
    "A pair shares a flux as written. It is not proof of conservation. A finding is a candidate, not a defect.",
    "Fluxes match when their factors are the same after names are resolved, in any order. `a*(b+c)` and `a*b+a*c` do "
    "not match, nor does a flux summed first and posted later.",
    "Order is the order of the text. A loop can run a later line before an earlier one on its next pass.",
    "A module variable used as a subscript, such as ihru, is assumed to hold still unless a followed routine assigns it.",
    "Two layers or elements are called different only when their subscripts are literals or offsets of one index.",
    "Units are compared as documented in the source and never converted.",
    "Pointers, ASSOCIATE, EQUIVALENCE, COMMON, generic and type-bound calls, and WHERE are not interpreted.",
    "A whole-record assignment is read as acting on the named component; the operator's own effect is given when known.",
]


def _track(pinned: PinnedSource, root: Scope, role: str, asked: str, module: str) -> Tracked:
    """The one variable a request means, or :class:`Unverifiable` with the choices."""
    path = field_path(asked)
    if path is None:
        raise ValueError(f"{role} must be a Fortran name or component path")
    name, *parts = path.split("%")
    names, index = pinned.names, pinned.index
    binding = names.module_variable(module.lower(), name) if module else names.resolve(root, name)
    if binding.kind == UNDECLARED:
        # The root need not import what the routines below it change.
        found = index.module_variables_named(name)
        if len(found) != 1:
            raise Unverifiable(
                "ambiguous_name" if found else "unknown_variable",
                f"{name} is not visible in {root.proc.name}, and {len(found) or 'no'} modules declare it.",
                role=role, asked=asked, modules=[item.module for item in found])
        binding = names.module_variable(found[0].module.lower(), name)
    if binding.kind not in (MODULE_VARIABLE, LOCAL, ARGUMENT):
        raise Unverifiable("unresolved_name", f"What {name} is in {root.proc.name} is not settled: {binding.describe()}.",
                           role=role, asked=asked, bound_to=binding.json())
    state, why = names.component(binding, parts)
    if state != "known":
        raise Unverifiable(f"component_{state}", f"{path} cannot be followed: {why}.", role=role, asked=asked)
    vartype, units = binding.vartype, None
    declared = index.module_variable(binding.owner or "", binding.name) if binding.kind == MODULE_VARIABLE else next(
        (item for item in (*root.proc.arguments, *root.proc.locals) if item.name.lower() == name), None)
    units = declared.units if declared else None
    for part in parts:
        record = index.derived_type(re.search(r"\(\s*(\w+)\s*\)", vartype or "").group(1))
        found_field = next(item for item in record.fields if item.name.lower() == part)
        vartype, units = found_field.vartype, found_field.units
    base = f"{binding.owner}::{binding.name}" if binding.kind == MODULE_VARIABLE else f"{name}#v0"
    return Tracked(role, path, "%".join((base, *parts)), vartype, units,
                   bool(re.match(r"\s*(?:type|class)\s*\(", vartype or "", re.IGNORECASE)))


def _calls(walk: Walk) -> list[dict[str, Any]]:
    rows = []
    spelled_as: dict[int, set[str]] = {}
    for event in walk.events:
        if event.role:
            spelled_as.setdefault(event.visit.id, set()).add(event.raw.update.path)
    for visit in walk.visits:
        row: dict[str, Any] = {"visit": visit.id, "procedure": visit.name,
                               "defined_at": f"{visit.scope.file}:{visit.scope.start}", "depth": visit.depth}
        if visit.parent:
            call = visit.call
            row.update(from_visit=visit.parent.id, call=walk.pinned.evidence(visit.parent.scope, call["item"]),
                       call_in_statement=call["call_in_statement"], form=call["form"], carried_by=call["carried_by"])
            if call["renamed_import"]:
                row["renamed_import"] = True
        row["changes_it_as"] = sorted(spelled_as.get(visit.id, ()))
        rows.append(row)
    return rows


def _change(walk: Walk, finder: Finder, event: Event) -> dict[str, Any]:
    visit = event.visit
    row = {"visit": visit.id, "role": event.role, "operation": event.operation, "relation": event.relation,
           "target": event.raw.update.target, "element": event.element, "unit": finder.unit(event),
           "fluxes": [item.json() for item in event.fluxes], **walk.pinned.evidence(visit.scope, event.raw.update.item)}
    if bound := event.raw.update.change.bounded_by:
        row["limited_by"] = bound
    if event.unreachable:
        row["cannot_run_here"] = event.unreachable
    if event.relation == "containing_record" and (
            called := operators_at(walk.index, visit.name, event.line, event.raw.update.path)):
        row["operators"] = called
    leaves = [f"{visit.scope.file}:{leave.item.line}" for leave in visit.body.leaves if leave.ordinal < event.raw.ordinal
              and (leave.loop is None or leave.loop[0] <= event.line <= leave.loop[1])]
    if leaves:
        row["may_be_skipped_by"] = leaves
    return row


def _changes(walk: Walk, finder: Finder) -> list[dict[str, Any]]:
    """One row per statement. A statement reached again lists the other visits."""
    rows: dict[tuple, dict[str, Any]] = {}
    for event in walk.events:
        if not event.role:
            continue
        key = event.visit.name, event.raw.ordinal
        if key not in rows:
            rows[key] = {**_change(walk, finder, event), "occurrences": 1, "also_in_visits": []}
            continue
        rows[key]["occurrences"] += 1
        if len(rows[key]["also_in_visits"]) < 10:
            rows[key]["also_in_visits"].append({"visit": event.visit.id, "element": event.element, **(
                {"cannot_run_here": event.unreachable} if event.unreachable else {})})
    return list(rows.values())


def _operator_gaps(walk: Walk) -> None:
    """Operators on whole records that leave out the component being followed."""
    sites = walk.index.operators_by_site()
    for event in walk.events:
        if event.role != "pool" or event.relation != "containing_record":
            continue
        component = event.path.rsplit("%", 1)[1]
        for use in sites.get((event.visit.name.lower(), event.line), ()):
            if not use.resolved:
                walk.gap("operator", f"Which function ({use.operator}) calls is not settled: {use.reason}.", at=event.at)
                continue
            effect = field_operations(walk.index, use, component)
            if effect and effect["status"] != "assigned":
                walk.gap("operator", f"{use.function}, called by ({use.operator}), is not shown to set {component} on "
                         f"every path ({effect['status']}).", at=event.at)


def _aliases(walk: Walk) -> None:
    """One value reached under two names in one visit."""
    seen: dict[tuple[int, str], set[str]] = {}
    for event in walk.events:
        if event.role:
            seen.setdefault((event.visit.id, event.path), set()).add(event.raw.update.path.split("%")[0])
    for (number, path), names in seen.items():
        if len(names) > 1:
            walk.gap("two_names", f"{walk.visits[number].name} reaches {path} as {' and '.join(sorted(names))}. Fortran "
                     "does not promise that a change under one shows under the other.")
    for visit in walk.visits:
        carried = [(row["carries"], row["means"]) for row in visit.call.get("carried_by", ())
                   if row["relation"] != "in_expression"]
        if len(set(carried)) < len(carried):
            walk.gap("two_names", f"One value is passed to {visit.name} as two arguments.",
                     at=f"{visit.parent.scope.file}:{visit.line}")


def _fit(report: dict[str, Any], budget: int) -> dict[str, Any]:
    """Drop rows from the largest section until the JSON fits, and count them."""
    size = len(json.dumps(report, indent=1))
    while size > budget:
        name = max((item for item in SECTIONS if report.get(item)), default=None,
                   key=lambda item: len(json.dumps(report[item], indent=1)))
        if name is None:
            break
        rows = report[name]
        keep = max(0, min(len(rows) - 1, int(len(rows) * budget / size)))
        count = report["counts"][name]
        start = count.get("next_offset", count["total"]) - len(rows)
        report[name] = rows[:keep]
        count.update(shown=keep, omitted=count["total"] - keep, next_offset=start + keep, cut_to_fit=True)
        size = len(json.dumps(report, indent=1))
    return report


def mass_balance(index: SourceIndex, source: PinnedSource | Path | str | None, root: str, pool: str, *,
                 budgets: tuple[str, ...] = (), only: tuple[str, ...] = (), module: str = "",
                 bounds: Bounds = Bounds(), section: str = "", offset: int = 0, limit: int = DEFAULT_LIMIT,
                 max_bytes: int = DEFAULT_BYTES) -> dict[str, Any]:
    """Follow ``pool`` through every call below ``root`` and set it beside ``budgets``.

    ``only`` limits which routines are entered. ``module`` names the module that
    declares ``pool`` when several do.
    """
    root = _check_name("root", root)
    only = tuple(_check_name("only", name).lower() for name in only)
    if module:
        module = _check_name("module", module)
    if type(max_bytes) is not int or not MIN_BYTES <= max_bytes <= MAX_BYTES:
        raise ValueError(f"max_bytes must be from {MIN_BYTES} to {MAX_BYTES}")
    if any(field_path(name) is None for name in (pool, *budgets)):
        raise ValueError("pool and budget must be Fortran names or component paths")
    paged({name: [] for name in SECTIONS}, section, offset, limit)  # a bad page is refused before any work
    head: dict[str, Any] = {"root": root, "pool": {"asked": pool}, "budgets": [{"asked": name} for name in budgets]}
    tail = {"pin": pin(index), "limits": LIMITS}
    try:
        pinned = PinnedSource.open(index, source)
        if not index.reads_indexed:
            raise Unverifiable("facts_without_reads", "These facts carry no reads; the RHS sidecar is missing.")
        scope = pinned.scope(root)
        for name in only:
            pinned.scope(name)
        tracked = [_track(pinned, scope, "pool", pool, module), *(
            _track(pinned, scope, "budget", name, "") for name in dict.fromkeys(budgets))]
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, **problem.json(), **tail}

    walk = Walk(pinned, scope, bounds, frozenset(only))
    walk.run(tracked)
    finder = Finder(walk)
    finder.run()
    _operator_gaps(walk)
    _aliases(walk)
    if not any(event.role == "pool" for event in walk.events):
        walk.gap("no_change", f"No followed statement changes {tracked[0].asked}.")
    if not budgets:
        walk.gap("no_budget", "No budget was named, so nothing is said about missing budget updates.")
    walk.gap("balance", "Whether anything balances needs a run: one HRU, one period. Ask Investigator.")
    if walk.unselected:
        walk.gap("not_selected", "These routines can reach the pool or a budget but were left out by `only`.",
                 callees=sorted(walk.unselected, key=str.casefold))
    if walk.skipped:
        names = sorted(walk.skipped, key=str.casefold)
        walk.gap("not_related", f"{len(names)} called routines were not entered: no statement in them or below them is "
                 "indexed as touching the pool or a budget.", callees=names[:40], omitted=max(0, len(names) - 40))

    def shown(item: Tracked) -> dict[str, Any]:
        return {"asked": item.asked, "means": item.path, "unit": item.units, "whole_record": item.is_record}

    sections = {"calls": _calls(walk), "changes": _changes(walk, finder), "pairs": finder.pairs,
                "transfers": finder.transfers, "findings": finder.findings, "gaps": walk.gaps}
    kinds: dict[str, int] = {}
    for row in finder.findings:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    watch: dict[str, dict[str, Any]] = {}
    for row in finder.findings:
        for place in row["inspect"]:
            watch.setdefault(place["at"], place)
    report = {
        **head, "status": REPORTED, "root": scope.proc.name, "pool": shown(tracked[0]),
        "budgets": [shown(item) for item in tracked[1:]],
        "walk": {"complete": not walk.cuts, "visits": len(walk.visits), "routines": len({
            visit.name.lower() for visit in walk.visits}), "deepest": max(visit.depth for visit in walk.visits),
            "stopped_by": dict(walk.cuts), "bounds": vars(bounds), "only": list(only)},
        "finding_kinds": kinds, **paged(sections, section, offset, limit),
        "pointers": {"investigator": {
            "question": f"Over one day in one HRU, does the change in {tracked[0].asked} equal the fluxes posted for it?",
            "source_commit": index.provenance.source_commit,
            "source_fingerprint": index.provenance.source_fingerprint,
            "watch": sorted(watch)[:40], "omitted": max(0, len(watch) - 40)}}, **tail}
    return _fit(report, max_bytes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tamandua.index.mass_balance", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", help="routine to start from, e.g. hru_control")
    parser.add_argument("--pool", required=True, metavar="PATH", help="the pool, e.g. soil1%%mn%%no3")
    parser.add_argument("--budget", action="append", default=[], metavar="PATH",
                        help="budget record or field, e.g. hnb_d (repeatable)")
    parser.add_argument("--module", default="", help="module that declares the pool, when several do")
    parser.add_argument("--only", action="append", default=[], metavar="ROUTINE",
                        help="enter only these routines below the root (repeatable)")
    parser.add_argument("--source", type=Path, default=None, help="SWAT+ checkout the facts were built from")
    parser.add_argument("--facts", type=Path, default=None, help="facts file from swatplus-build (default: bundled)")
    parser.add_argument("--section", default="", choices=("", *SECTIONS), help="only this section's rows")
    parser.add_argument("--offset", type=int, default=0, help="first row, with --section")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="rows per section")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_BYTES, help="most JSON to return")
    for name in ("depth", "fanout", "visits", "work"):
        parser.add_argument(f"--max-{name}", type=int, default=getattr(Bounds(), name))
    parser.add_argument("--out", type=Path, default=None, help="write the JSON here (default: standard output)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = mass_balance(
            _load(args.facts), args.source, args.root, args.pool, budgets=tuple(args.budget), only=tuple(args.only),
            module=args.module, section=args.section, offset=args.offset, limit=args.limit, max_bytes=args.max_bytes,
            bounds=Bounds(args.max_depth, args.max_fanout, args.max_visits, args.max_work))
        text = json.dumps(report, indent=1) + "\n"
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8", newline="\n")
    except (IndexError_, OSError, ValueError) as exc:
        parser.exit(2, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
