"""What changed between two versions of SWAT+, from two sets of facts.

A text diff says which lines differ. It cannot say that a read statement moved
forty lines and still reads the same columns, or that one new component in a
derived type shifted every later value of an input file. Both are visible in
facts, so this compares facts:

``inputs``
    Each input file's records: column order, type, repeats, declared defaults,
    links to other files, the lines skipped before data, and the loops and
    conditions around the read.
``writers``
    Assignments added, removed or changed, per variable.
``guards``
    Assignments and calls under different conditions or loops, including an
    assignment edited together with its condition.
``operators``
    What the functions behind ``a / b`` on whole records do to each field.

Line numbers are evidence and never identity: a statement found again at
another line is counted as *moved*. That says nothing about the conditions and
loops around it, which are tallied beside it as the same, changed or not
determined. Everything else here follows from two rules.

* **A section that cannot be compared says so.** Facts from different parsers,
  or that predate a section, yield ``not_compared`` with the reason. Never an
  empty list, which would read as "nothing changed".
* **A source change is a fact; its effect is not.** Where a changed value is
  used next is listed under :data:`PREDICTED`. Nothing here ran the model.

Needs neither the parser nor a checkout. :mod:`tamandua.index.dataset_check`
adds what the two versions make of one dataset.
"""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable

from tamandua import __version__
from tamandua.index.build import (
    LOGICAL_IF_WRITER_FORMAT, NESTED_TARGET_WRITER_FORMAT, IndexError_, IOUse, SourceIndex, _under, field_path, path_prefixes,
)
from tamandua.index.context import ContextRegion
from tamandua.index.layouts import (
    LAYOUT_FORMAT, Column, FileLayout, Record, Unlinked, _is_local, _split_top, file_layouts, input_links,
)
from tamandua.index.operator_effects import FunctionEffects, effects_json, function_effects
from tamandua.index.operators import OperatorUse
from tamandua.index.reads import _IF, _LABEL, _assignment, _closing
from tamandua.index.snapshot import load_snapshot, rhs_path_for

#: Bumped whenever the shape of the JSON report changes.
COMPARISON_FORMAT = "2"

SECTIONS = ("inputs", "writers", "guards", "operators")
COMPARED, PARTIAL, NOT_COMPARED = "compared", "partial", "not_compared"
PREDICTED = "predicted, unverified"

#: Oldest index format whose facts hold what a section compares.
_FIELD_DECLARATIONS, _LINKS, _CONTEXTS, _OPERATORS = 4, 5, 8, 9
_MAX_READERS = 10

LIMITS = (
    "Static source evidence only. Neither version was run, and no difference listed here is a confirmed "
    "change in results. Compare outputs separately.",
    "Statements are compared as text, ignoring case, spacing and the spelling of relational operators. Two "
    "ways of writing the same arithmetic count as a change.",
    "The same statement repeated in one procedure is matched in source order; such pairs are marked "
    "`repeated` where the match could be another one.",
    "`Same conditions and loops` means the same text around the statement inside its own routine. A changed "
    "caller, an earlier RETURN, CYCLE or EXIT, or another value in the same condition is not seen.",
    "An assignment whose text changed is paired with its earlier self only when it is the one left unmatched for "
    "that variable in the routine on each side. Other combinations are listed as `unpaired`, never as a change.",
    "A value read through a character buffer is tied to its file because the same procedure reads the file's "
    "line into that buffer first. That is an inference, marked `buffered`.",
    "Two files are only ever a `possible_rename`; the source does not say one replaced the other.",
    "Not compared: output file columns, FORMAT text, READ options, arguments passed in calls, values set "
    "through pointers or by a called routine, preprocessor choices, and compiler settings.",
    "`source_commit` is the checkout's HEAD when the facts were built. Uncommitted edits show only in "
    "`source_fingerprint`.",
)


# ------------------------------------------------------------------ spelling

_QUOTED = re.compile(r"('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\")")
_RELATIONAL = {".eq.": "==", ".ne.": "/=", ".lt.": "<", ".le.": "<=", ".gt.": ">", ".ge.": ">="}
_RELATIONAL_RE = re.compile("|".join(re.escape(item) for item in _RELATIONAL))
_LOOP_INDEX = re.compile(r"^do\w+=(?!=)")


def spelled(text: str) -> str:
    """Code with its case, spacing and relational spelling evened out."""
    def plain(part: str) -> str:
        return _RELATIONAL_RE.sub(lambda found: _RELATIONAL[found.group(0)], re.sub(r"\s+", "", part).lower())

    return "".join(part if position % 2 else plain(part) for position, part in enumerate(_QUOTED.split(text)))


def _same_value(old: str | None, new: str | None) -> bool:
    """Whether two declared defaults are the same value: ``0.`` and ``0.0``."""
    if old is None or new is None:
        return old == new
    if spelled(old) == spelled(new):
        return True
    try:
        return Decimal(re.sub("[dD]", "e", old.strip())) == Decimal(re.sub("[dD]", "e", new.strip()))
    except InvalidOperation:
        return False


# ------------------------------------------------------------- one statement


@dataclass(frozen=True)
class _Site:
    """One statement, with what surrounds it. ``line`` is evidence only."""

    procedure: str
    line: int
    at: str
    text: str
    key: str
    #: ``context_at``'s status; only ``available`` and ``partial`` are known.
    status: str = "not_indexed"
    guards: tuple[str, ...] = ()
    loops: tuple[str, ...] = ()
    shown_guards: tuple[str, ...] = ()
    shown_loops: tuple[str, ...] = ()

    @property
    def known(self) -> bool:
        return self.status in ("available", "partial")

    @property
    def surroundings(self) -> tuple[Any, Any]:
        return (self.guards, self.loops) if self.known else (None, None)

    def json(self) -> dict[str, Any]:
        row: dict[str, Any] = {"at": self.at, "procedure": self.procedure, "statement": self.text}
        if self.known:
            row.update(guards=list(self.shown_guards), loops=list(self.shown_loops))
        else:
            row["context"] = self.status
        return row


def _condition(text: str) -> str:
    """``if (a) x = 1`` and ``if (a) then`` as the same guard, ``if (a)``."""
    text = _LABEL.sub("", text)
    match = _IF.search(text)
    close = _closing(text, match.end() - 1) if match else None
    return text if match is None or close is None else f"if {text[match.end() - 1:close + 1]}"


def _guard(region: ContextRegion) -> tuple[str, str]:
    shown = _condition(region.statement) if region.kind in ("if", "logical if", "else if") else region.statement
    if region.prior_tests_false:
        earlier = "; ".join(_condition(item.statement) for item in region.prior_tests_false)
        shown = f"{'else ' if region.kind == 'else if' else ''}{shown} [not: {earlier}]"
    return spelled(shown), f"{shown} (line {region.line})"


class _Side:
    """One version, with the lookups a comparison repeats."""

    def __init__(self, index: SourceIndex):
        self.index = index
        self._read_keys = sorted(index.reads)
        self._surroundings: dict[tuple[str, int], dict[str, Any]] = {}

    def at(self, procedure: str, line: int) -> str:
        proc = self.index.procedure(procedure)
        return f"{proc.path if proc else procedure}:{line}"

    def site(self, procedure: str, line: int, text: str, key: str | None = None) -> _Site:
        cached = self._surroundings.get((procedure.lower(), line))
        if cached is None:
            status, regions, _ = self.index.context_at(procedure, line)
            guards = [_guard(item) for item in regions if item.kind != "do"]
            loops = [item for item in regions if item.kind == "do"]
            cached = self._surroundings[procedure.lower(), line] = {
                "status": status,
                "guards": tuple(item[0] for item in guards), "shown_guards": tuple(item[1] for item in guards),
                # `do i = 1, n` and `do j = 1, n` repeat the same number of times.
                "loops": tuple(_LOOP_INDEX.sub("do*=", spelled(item.statement)) for item in loops),
                "shown_loops": tuple(f"{item.statement} (line {item.line})" for item in loops)}
        return _Site(procedure, line, self.at(procedure, line), text, spelled(text) if key is None else key, **cached)

    def scope(self, procedure: str, path: str) -> str:
        proc, root = self.index.procedure(procedure), path.split("%")[0]
        if proc and any(item.name.lower() == root for item in proc.arguments):
            return "argument"
        return "local" if _is_local(proc, root) else "shared"

    def used_in(self, path: str) -> dict[str, Any] | None:
        """Procedures that read ``path``, a part of it, or a record holding it."""
        if not self.index.reads_indexed:
            return None
        found = [item for key in [*path_prefixes(path), *_under(self._read_keys, path)]
                 for item in self.index.reads.get(key, ())]
        names = sorted({item.procedure for item in found}, key=str.casefold)
        return {"read_sites": len({item.site for item in found}), "read_by": names[:_MAX_READERS],
                "omitted_procedures": max(0, len(names) - _MAX_READERS)}


def _downstream(old: _Side, new: _Side, path: str) -> dict[str, Any]:
    """Where a changed value goes next. A place to look, never a result."""
    row: dict[str, Any] = {"label": PREDICTED}
    found = new.used_in(path)
    if found is None:
        return {**row, "basis": "not available: the new facts carry no reads (RHS sidecar)"}
    if found["read_sites"]:
        return {**row, "basis": f"statements in the new source that read {path}", **found}
    before = old.used_in(path)
    if before and before["read_sites"]:
        return {**row, "basis": f"nothing in the new source reads {path}; these read it in the old source", **before}
    return {**row, "basis": f"no indexed statement reads {path}", **found}


def _pair(old: list[_Site], new: list[_Site]) -> tuple[list[tuple[_Site, _Site, bool]], list[_Site], list[_Site], bool]:
    """Match one procedure's statements with their later selves, never by line.

    Same text and surroundings first, then same text alone. The last step only
    matches when both sides hold the same number, because otherwise which one
    is new, and so whose guards changed, is a guess. Returns the pairs, what is
    left of each side, and whether any of what is left repeats a matched text.
    """
    pairs: list[tuple[_Site, _Site, bool]] = []
    steps: list[Callable[[_Site], Any]] = [
        lambda item: (item.key, item.surroundings), lambda item: (item.key, item.surroundings[0]),
        lambda item: item.key]
    for step, key in enumerate(steps):
        ours, theirs = defaultdict(list), defaultdict(list)
        for item in sorted(old, key=lambda item: item.line):
            ours[key(item)].append(item)
        for item in sorted(new, key=lambda item: item.line):
            theirs[key(item)].append(item)
        used: set[int] = set()
        for name, mine in ours.items():
            others = theirs.get(name, [])
            if step == 2 and len(mine) != len(others):
                continue
            for left, right in zip(mine, others):
                pairs.append((left, right, max(len(mine), len(others)) > 1))
                used.update((id(left), id(right)))
        old = [item for item in old if id(item) not in used]
        new = [item for item in new if id(item) not in used]
    matched = {item.key for pair in pairs for item in pair[:2]}
    repeated = any(item.key in matched for item in [*old, *new]) or bool(
        {item.key for item in old} & {item.key for item in new})
    return pairs, old, new, repeated


def _differs(old: _Site, new: _Site) -> dict[str, bool] | None:
    """Which surroundings changed; ``None`` when either side's are not known.

    ``partial`` surroundings may lack a region, so what they show can differ
    but cannot be confirmed the same.
    """
    if not (old.known and new.known):
        return None
    found = {"guards_changed": old.guards != new.guards, "loops_changed": old.loops != new.loops}
    return found if any(found.values()) or old.status == new.status == "available" else None


#: What a pair of statements says about its surroundings; exactly one applies.
SURROUNDINGS = ("same", "guards_changed", "loops_changed", "guards_and_loops_changed", "not_determined")


def _outcome(differs: dict[str, bool] | None) -> str:
    if differs is None:
        return "not_determined"
    return {(False, False): "same", (True, False): "guards_changed", (False, True): "loops_changed",
            (True, True): "guards_and_loops_changed"}[differs["guards_changed"], differs["loops_changed"]]


def _tally(counts: Counter[str]) -> dict[str, int]:
    return {"total": sum(counts.values()), **{name: counts[name] for name in SURROUNDINGS}}


# -------------------------------------------------------------------- inputs


@dataclass
class _Read:
    """One record as one side reads it."""

    record: Record
    site: _Site
    #: The character variable the line was read into first, if it was.
    buffer: str | None = None

    @property
    def keys(self) -> list[tuple[str, str]]:
        return [(column.name.lower(), column.path.lower()) for column in self.record.columns]

    @property
    def signature(self) -> tuple:
        return tuple((*key, spelled(column.vartype or ""), spelled(column.repeat or ""))
                     for key, column in zip(self.keys, self.record.columns))


@dataclass
class _File:
    name: str
    layout: FileLayout | None
    reads: list[_Read]
    #: Every read statement on the file, layout or not.
    statements: list[IOUse]

    @property
    def readers(self) -> set[str]:
        return {use.procedure.lower() for use in self.statements}


class _Inputs:
    """One side's input files, with buffered reads tied back to their file."""

    def __init__(self, side: _Side, links: bool):
        self.side = side
        index = side.index
        self.layouts = file_layouts(index)
        self.unlinked: list[Unlinked] = input_links(index)[1] if links else []
        self.files: dict[str, _File] = {}
        buffers: dict[tuple[str, str], set[str]] = defaultdict(set)
        for key, uses in index.io_by_file.items():
            for use in uses:
                if use.op == "read" and not key.startswith("unit_") and len(use.fields) == 1:
                    buffers[use.procedure.lower(), use.fields[0].strip().lower()].add(key)
        for key, uses in index.io_by_file.items():
            statements = [use for use in uses if use.op == "read"]
            if key.startswith("unit_") or not statements:
                continue
            layout = self.layouts.get(key)
            reads = [self._read(record, record.buffered["buffer"] if record.buffered else None)
                     for record in (layout.records if layout else [])]
            for use in statements:
                if use.buffered:
                    continue  # already linked to its physical record
                name = use.fields[0].strip().lower() if len(use.fields) == 1 else ""
                internal = self.layouts.get(f"unit_{name}") if name else None
                # Two files read into one buffer: which one a value came from is not known.
                if internal is None or len(buffers[use.procedure.lower(), name]) > 1:
                    continue
                for record in internal.records:
                    if record.procedure.lower() == use.procedure.lower() and _line(record.at) > use.line and \
                            all(item.record.at != record.at for item in reads):
                        reads.append(self._read(replace(record, role="buffered"), name))
            # A line read whole and then taken apart is described by its parts.
            taken = {item.buffer for item in reads if item.buffer}
            reads = [item for item in reads if item.buffer or
                     [column.path.lower() for column in item.record.columns] not in [[name] for name in taken]]
            self.files[key] = _File(uses[0].file, layout, reads, statements)
        #: Routines that read a unit handed to them, which no file is known for.
        self.passed_units: dict[str, list[str]] = defaultdict(list)
        for uses in index.io_by_file.values():
            for use in uses:
                proc = index.procedure(use.procedure)
                if use.op == "read" and use.unit and proc and any(
                        item.name.lower() == use.unit.lower() for item in proc.arguments):
                    self.passed_units[proc.name.lower()].append(side.at(proc.name, use.line))
        self._defaults = {(item.location, item.name.lower()): item.declaration
                          for derived in index.types.values() for item in derived.fields}

    def read_elsewhere(self, readers: Iterable[str]) -> str | None:
        """What this version may read from a file in a routine it hands the unit to."""
        found = {callee: self.passed_units[callee.lower()] for reader in sorted(readers)
                 for callee in self.side.index.callees_of(reader) if callee.lower() in self.passed_units}
        return None if not found else "; ".join(
            f"{name} reads a unit it is passed, at {', '.join(sites)}" for name, sites in found.items())

    def _read(self, record: Record, buffer: str | None = None) -> _Read:
        text = ", ".join(column.path for column in record.columns)
        return _Read(record, self.side.site(record.procedure, _line(record.at), text), buffer)

    def default(self, column: Column, procedure: str) -> str | None:
        """The value a column's variable holds if nothing is read into it."""
        name = re.sub(r"\(.*", "", column.name).strip().lower()
        declaration = self._defaults.get((column.declared_at or "", name))
        if declaration is not None:
            for entity in _split_top(declaration.partition("::")[2]):
                match = re.match(rf"{re.escape(name)}\s*(?:\([^=]*\))?\s*=(?!>)\s*(.+)$", entity,
                                 re.IGNORECASE | re.DOTALL)
                if match:
                    return match.group(1).strip()
            return None
        proc = self.side.index.procedure(procedure)
        for item in [*proc.arguments, *proc.locals] if proc else []:
            if item.name.lower() == name and "%" not in column.path:
                return item.initial
        module, _, _ = (column.declared_at or "").rpartition(":")
        variable = self.side.index.module_variable(module, name)
        return variable.initial if variable else None

    def column(self, read: _Read, position: int) -> dict[str, Any]:
        column = read.record.columns[position]
        row = {"position": position + 1, "name": column.name, "path": column.path, "vartype": column.vartype,
               "units": column.units, "default": self.default(column, read.record.procedure),
               "scope": self.side.scope(read.record.procedure, column.path.lower()), "declared_at": column.declared_at}
        if column.repeat is not None:
            row["repeat"] = column.repeat
        if column.references:
            row["references"] = [_reference(item) for item in column.references]
        return row


def _line(at: str) -> int:
    line = at.rpartition(":")[2]
    return int(line) if line.isdigit() else 0


def _reference(item: Any) -> dict[str, Any]:
    return {"file": item.file, "path": item.path, "evidence": list(item.evidence)}


def _match_records(old: list[_Read], new: list[_Read]) -> tuple[list[tuple[_Read, _Read, str]], list[_Read], list[_Read]]:
    """Which record of the new version is which of the old, and how that is known."""
    pairs: list[tuple[_Read, _Read, str]] = []
    old, new = list(old), list(new)

    def take(left: _Read, right: _Read, how: str) -> None:
        pairs.append((left, right, how))
        old[:] = [item for item in old if item is not left]
        new[:] = [item for item in new if item is not right]

    for same in (lambda item: (item.record.procedure.lower(), item.record.role, item.buffer),
                 lambda item: item.record.procedure.lower(), lambda item: None):
        for left in list(old):
            right = next((item for item in new if item.signature == left.signature and same(item) == same(left)), None)
            if right is not None:
                take(left, right, "same columns")
    # Shared columns decide, whatever their order; order only settles a tie.
    scored = sorted(((2 * sum((Counter(left.keys) & Counter(right.keys)).values()) / max(1, len(left.keys) + len(right.keys)),
                      SequenceMatcher(None, left.keys, right.keys, autojunk=False).ratio(), -a, -b, left, right)
                     for a, left in enumerate(old) for b, right in enumerate(new)), key=lambda row: row[:4], reverse=True)
    for score, _, _, _, left, right in scored:
        if score >= 0.5 and any(item is left for item in old) and any(item is right for item in new):
            take(left, right, "most columns the same")
    mains = [next((item for item in side if item.record.role == "main"), None) for side in (old, new)]
    if mains[0] and mains[1]:
        take(mains[0], mains[1], "both are the file's main record")
    if len(old) == len(new) == 1 and old[0].record.procedure.lower() == new[0].record.procedure.lower():
        take(old[0], new[0], "the only records left in the same reader")
    return pairs, old, new


def _first_difference(old: list[Any], new: list[Any]) -> int | None:
    for position in range(max(len(old), len(new))):
        if old[position:position + 1] != new[position:position + 1]:
            return position + 1
    return None


@dataclass
class _Alignment:
    """Which column of the new record is which of the old, by position."""

    #: The same column on both sides, in the old order.
    kept: list[tuple[int, int]]
    #: Of those, the ones that changed places with another column.
    reordered: set[tuple[int, int]]
    #: Of those, the ones pushed along by columns added or removed before them.
    shifted: set[tuple[int, int]]
    #: Different columns in the same place between the kept ones.
    replaced: list[tuple[int, int]]
    removed: list[int]
    added: list[int]
    #: Columns read more than once whose copies cannot be told apart.
    repeated: list[tuple[list[int], list[int]]]


def _align(old: list[Any], new: list[Any]) -> _Alignment:
    """Pair two records' columns by identity, then compare where they stand.

    A column's *place* counts only columns both versions read, so inserting or
    removing one shifts the rest without reordering them. A column that also
    still has its old position did not move, whatever happened around it.

    Copies of one column cannot be told apart. As many copies on both sides
    are paired in order to keep the count of places right, but a change among
    them is returned in ``repeated`` and never as a move of one of them.
    """
    ours, theirs = defaultdict(list), defaultdict(list)
    for position, key in enumerate(old):
        ours[key].append(position)
    for position, key in enumerate(new):
        theirs[key].append(position)
    copies = {key for key in ours if key in theirs and max(len(ours[key]), len(theirs[key])) > 1}
    uneven = {key for key in copies if len(ours[key]) != len(theirs[key])}
    kept = sorted(pair for key in ours if key in theirs and key not in uneven for pair in zip(ours[key], theirs[key]))
    place = {c: rank for rank, c in enumerate(sorted(c for _, c in kept))}
    out_of_place = {(a, c) for rank, (a, c) in enumerate(kept) if place[c] != rank and a != c}
    several = {pair for pair in kept if old[pair[0]] in copies}
    repeated = [(ours[key], theirs[key]) for key in ours if key in copies and (
        key in uneven or any(pair in out_of_place for pair in zip(ours[key], theirs[key])))]

    removed = [a for a, key in enumerate(old) if key not in theirs]
    added = [c for c, key in enumerate(new) if key not in ours]
    # Different columns between the same two places, as many on each side: one stands where the other did.
    befores, afters = [a for a, _ in kept], sorted(place)
    gaps: tuple[dict[int, list[int]], dict[int, list[int]]] = (defaultdict(list), defaultdict(list))
    for gap, items, known in ((gaps[0], removed, befores), (gaps[1], added, afters)):
        for position in items:
            gap[bisect_left(known, position)].append(position)
    replaced = [pair for rank, mine in gaps[0].items() if len(mine) == len(gaps[1].get(rank, ()))
                for pair in zip(mine, gaps[1][rank])]
    return _Alignment(
        kept, out_of_place - several, {pair for pair in kept if pair[0] != pair[1]} - out_of_place, replaced,
        [a for a in removed if a not in {pair[0] for pair in replaced}],
        [c for c in added if c not in {pair[1] for pair in replaced}], repeated)


class _InputComparison:
    def __init__(self, old: _Inputs, new: _Inputs, links: bool):
        self.old, self.new, self.links = old, new, links

    def _change(self, kind: str, affects: str, **more: Any) -> dict[str, Any]:
        return {"change": kind, "affects": affects, **{key: value for key, value in more.items() if value is not None}}

    def _after(self, column: Column, side: _Inputs, read: _Read) -> dict[str, Any] | None:
        """Only for a variable that outlives the reader: a local is a scratch value."""
        path = column.path.lower()
        return _downstream(self.old.side, self.new.side, path) \
            if side.side.scope(read.record.procedure, path) == "shared" else None

    def columns(self, old: _Read, new: _Read) -> list[dict[str, Any]]:
        found = _align(old.keys, new.keys)
        changes = [self._change(kind, "read", old=self.old.column(old, a), new=self.new.column(new, c),
                                downstream=self._after(new.record.columns[c], self.new, new))
                   for kind, pairs in (("reordered", sorted(found.reordered)), ("replaced", found.replaced))
                   for a, c in pairs]
        changes += [self._change("removed", "read", old=self.old.column(old, a),
                                 downstream=self._after(old.record.columns[a], self.old, old)) for a in found.removed]
        changes += [self._change("added", "read", new=self.new.column(new, c),
                                 downstream=self._after(new.record.columns[c], self.new, new)) for c in found.added]
        for mine, others in found.repeated:
            column = new.record.columns[others[0]]
            changes.append(self._change(
                "repeated_column", "read", column={"position": others[0] + 1, "name": column.name, "path": column.path},
                old_positions=[a + 1 for a in mine], new_positions=[c + 1 for c in others],
                old_repeats=self._repeats(old, mine), new_repeats=self._repeats(new, others),
                reason="the record reads it more than once, so which copy moved, came or went is not known",
                downstream=self._after(column, self.new, new)))
        # One declaration serves every copy, so the first pair says what became of it.
        copies = {a: position for mine, _ in found.repeated for position, a in enumerate(mine)}
        for a, c in sorted([*(pair for pair in found.kept if pair[0] not in copies),
                            *((mine[0], others[0]) for mine, others in found.repeated)]):
            changes += [item for item in self._same_column(old, a, new, c) if a not in copies or item["change"] != "repeat"]
        changes.sort(key=lambda item: (item.get("column") or item.get("new") or item["old"])["position"])
        return changes

    @staticmethod
    def _repeats(read: _Read, positions: list[int]) -> list[str | None] | None:
        found = [read.record.columns[position].repeat for position in positions]
        return found if any(found) else None

    def _same_column(self, old: _Read, a: int, new: _Read, c: int) -> list[dict[str, Any]]:
        left, right = old.record.columns[a], new.record.columns[c]
        changes = []

        def note(kind: str, affects: str, **more: Any) -> None:
            changes.append(self._change(kind, affects, old=self.old.column(old, a), new=self.new.column(new, c), **more))

        if spelled(left.vartype or "") != spelled(right.vartype or ""):
            note("type", "read", downstream=self._after(right, self.new, new))
        if spelled(left.repeat or "") != spelled(right.repeat or ""):
            note("repeat", "read")
        if not _same_value(self.old.default(left, old.record.procedure), self.new.default(right, new.record.procedure)):
            note("default", "default", downstream=self._after(right, self.new, new))
        if (left.units or "", left.description or "") != (right.units or "", right.description or ""):
            note("documentation", "documentation", described={"old": left.description, "new": right.description})
        if self.links:
            changes += self._link_changes(old, a, new, c)
        return changes

    def _link_changes(self, old: _Read, a: int, new: _Read, c: int) -> list[dict[str, Any]]:
        left, right = old.record.columns[a], new.record.columns[c]
        before = {(item.file, item.path): item for item in left.references}
        after = {(item.file, item.path): item for item in right.references}
        rows = []
        column = {"position": c + 1, "name": right.name, "path": right.path}

        def why(key: tuple[str, str], read: _Read, side: _Inputs) -> str | None:
            """What keeps the version without the link from ruling it out."""
            if read.buffer:
                return f"the column is read through {read.buffer}, and links are not derived for buffered reads"
            target = side.files.get(key[0])
            if target is not None and (target.layout is None or any(item.buffer for item in target.reads)):
                return f"{key[0]} is still read there, but its columns are not derived directly from the file"
            return next((f"the comparison is still made at {item.at} ({item.compares}): {item.reason}"
                         for item in side.unlinked
                         if {right.path.lower(), key[1]} <= {field_path(part) for part in
                                                            re.split(r"\s(?:==|/=)\s", item.compares)}), None)

        gone, came = [key for key in before if key not in after], [key for key in after if key not in before]
        for key in list(gone):
            other = next((item for item in came if item[1] == key[1]), None)
            if other:
                gone.remove(key)
                came.remove(other)
                rows.append(self._change("link_target_file", "link", column=column, old=_reference(before[key]),
                                         new=_reference(after[other])))
        for keys, kind, side_name, source, read, side in (
                (gone, "link_removed", "old", before, new, self.new), (came, "link_added", "new", after, old, self.old)):
            for key in keys:
                reason = why(key, read, side)
                rows.append(self._change(kind if reason is None else "link_not_determined", "link", column=column,
                                         **{side_name: _reference(source[key])}, reason=reason))
        return rows

    def record(self, old: _Read, new: _Read, how: str) -> dict[str, Any]:
        changes = self.columns(old, new)
        if old.buffer != new.buffer:
            changes.insert(0, self._change(
                "read_form", "read", old=f"through {old.buffer}" if old.buffer else "directly from the file",
                new=f"through {new.buffer}" if new.buffer else "directly from the file",
                note="A list-directed read of the file continues onto the next line when a line is short. A read "
                     "from a character variable cannot; it fails instead."))
        differs = _differs(old.site, new.site)
        if differs and differs["loops_changed"]:
            changes.append(self._change("row_repeat", "read", old=list(old.site.shown_loops),
                                        new=list(new.site.shown_loops)))
        if differs and differs["guards_changed"]:
            changes.append(self._change("read_guard", "guard", old=list(old.site.shown_guards),
                                        new=list(new.site.shown_guards)))
        row: dict[str, Any] = {
            "old": self._where(old), "new": self._where(new), "matched_by": how,
            "moved": old.site.at != new.site.at, "changes": changes}
        first = _first_difference([key for key in old.signature], [key for key in new.signature])
        if first is not None:
            row["first_changed_position"] = first
            row["columns_shifted"] = len(_align(old.keys, new.keys).shifted)
            row["positions_changed"] = [
                {"position": position + 1, "old": old.record.columns[position].path if position < len(old.keys) else None,
                 "new": new.record.columns[position].path if position < len(new.keys) else None}
                for position in range(max(len(old.keys), len(new.keys)))
                if old.keys[position:position + 1] != new.keys[position:position + 1]]
            row["affected_rows"] = f"every line this record reads, from value {first}"
            if any(column.repeat for read in (old, new) for column in read.record.columns[:first]):
                row["position_note"] = "a repeating group comes first, so the position in the file depends on its count"
        elif any(item["affects"] == "read" for item in changes):
            row["affected_rows"] = "every line this record reads"
        if old.record.unresolved or new.record.unresolved:
            row["incomplete"] = [*old.record.unresolved, *new.record.unresolved]
        if differs is None:
            row["guards_not_determined"] = {"old": old.site.status, "new": new.site.status}
        return row

    @staticmethod
    def _where(read: _Read) -> dict[str, Any]:
        return {"at": read.site.at, "procedure": read.record.procedure, "role": read.record.role,
                "columns": len(read.record.columns), **({"buffered": read.buffer} if read.buffer else {})}

    def _whole(self, side: _Inputs, read: _Read) -> dict[str, Any]:
        return {**self._where(read), "column_list": [side.column(read, position)
                                                     for position in range(len(read.record.columns))]}

    def file(self, old: _File, new: _File) -> dict[str, Any]:
        row: dict[str, Any] = {"file": new.name, "records": [], "removed_records": [], "added_records": [], "notes": []}
        for name, view in (("old", old), ("new", new)):
            if not view.reads:
                row["status"] = "not_comparable"
                row["notes"].append(f"The {name} version reads this file at "
                                    f"{', '.join(self._statements(name, view))}, but no columns could be derived.")
        if "status" in row:
            return row
        pairs, gone, came = _match_records(old.reads, new.reads)
        row["records"] = [self.record(*pair) for pair in pairs]
        row["removed_records"] = [self._whole(self.old, item) for item in gone]
        row["added_records"] = [self._whole(self.new, item) for item in came]
        for missing, name, side, readers in ((gone, "new", self.new, new.readers), (came, "old", self.old, old.readers)):
            elsewhere = side.read_elsewhere(readers) if missing else None
            if elsewhere:
                row["notes"].append(f"{'Removed' if name == 'new' else 'Added'} records may still be read by the {name} "
                                    f"version: {elsewhere}. The facts do not tie that read to this file.")
        if old.layout and new.layout:
            before, after = old.layout.preamble, new.layout.preamble

            def reads(lines: list[Any]) -> list[Any]:
                return [line.kind if line.kind == "text" else [spelled(item) for item in line.reads] for line in lines]

            if reads(before) != reads(after):
                row["lines_before_data"] = {
                    "affects": "read", "old": [{"at": line.at, "reads": line.reads} for line in before],
                    "new": [{"at": line.at, "reads": line.reads} for line in after]}
        else:
            row["notes"].append("The lines read before the data were not derived on both sides, so a change there "
                                "is not ruled out.")
        # A single-column line can be classed as preamble in one version and a
        # record in the other; the columns above are compared all the same.
        affects = {change["affects"] for record in row["records"] for change in record["changes"]}
        if gone or came or "lines_before_data" in row:
            affects.add("read")
        row["affects"] = sorted(affects)
        moved = any(record["moved"] for record in row["records"])
        row["status"] = "changed" if affects - {"documentation"} else (
            "documentation_only" if affects else "moved" if moved else "unchanged")
        return row

    def _statements(self, side: str, view: _File) -> list[str]:
        inputs = self.old if side == "old" else self.new
        return [inputs.side.at(use.procedure, use.line) for use in view.statements]

    @staticmethod
    def _uncertain_file(side: _Inputs, key: str) -> dict[str, Any]:
        """A file known only from reads on a passed unit may be filed wrongly."""
        if all(reader in side.passed_units for reader in side.files[key].readers):
            return {"notes": ["Every read of it is on a unit passed as an argument, so the file name is not certain."]}
        return {}

    def _renames(self, gone: list[str], came: list[str]) -> dict[str, list[tuple[str, str]]]:
        """For each file only the old version reads, what may have replaced it."""
        def defaults(side: _Inputs) -> dict[str, str]:
            named = {}
            for derived in side.side.index.types.values():
                for item in derived.fields:
                    match = re.search(r"=\s*[\"']([^\"']+)[\"']", item.declaration or "")
                    if match:
                        named[item.path.lower()] = match.group(1).strip().lower()
            return named

        before, after = defaults(self.old), defaults(self.new)
        found: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for old in gone:
            for new in came:
                component = next((path for path, name in before.items() if name == old and after.get(path) == new), None)
                shared = self.old.files[old].readers & self.new.files[new].readers
                if component:
                    found[old].append((new, f"the default file name in {component} changed"))
                elif shared:
                    found[old].append((new, f"read by the same routine, {', '.join(sorted(shared))}"))
        return found

    def report(self, only: str = "") -> dict[str, Any]:
        only = only.strip().lower()
        keys = sorted(set(self.old.files) | set(self.new.files))
        gone = [key for key in keys if key not in self.new.files]
        came = [key for key in keys if key not in self.old.files]
        candidates = self._renames(gone, came)
        claimed = Counter(new for options in candidates.values() for new, _ in options)
        renamed = {old: options[0] for old, options in candidates.items()
                   if len(options) == 1 and claimed[options[0][0]] == 1}
        rows = []
        for key in keys:
            if key in came:
                source = next((old for old, (new, _) in renamed.items() if new == key), None)
                if source or (only and only != key):
                    continue
                rows.append({"file": self.new.files[key].name, "status": "added", "affects": ["read"],
                             "read_at": self._statements("new", self.new.files[key]),
                             **self._uncertain_file(self.new, key),
                             "possibly_from": [{"file": old, "basis": basis} for old, options in candidates.items()
                                               for new, basis in options if new == key],
                             "added_records": [self._whole(self.new, item) for item in self.new.files[key].reads]})
            elif key in gone:
                if key in renamed:
                    other, basis = renamed[key]
                    if only and only not in (key, other):
                        continue
                    rows.append({**self.file(self.old.files[key], self.new.files[other]), "status": "possible_rename",
                                 "old_file": self.old.files[key].name, "basis": basis})
                elif not only or only == key:
                    rows.append({"file": self.old.files[key].name, "status": "removed", "affects": ["read"],
                                 "read_at": self._statements("old", self.old.files[key]),
                                 **self._uncertain_file(self.old, key),
                                 "possibly_now": [{"file": new, "basis": basis} for new, basis in candidates.get(key, ())],
                                 "removed_records": [self._whole(self.old, item) for item in self.old.files[key].reads]})
            elif not only or only == key:
                rows.append(self.file(self.old.files[key], self.new.files[key]))
        counts = Counter(row["status"] for row in rows)
        kinds = Counter(change["change"] for row in rows for record in row.get("records", ())
                        for change in record["changes"])
        return {"summary": {"files": dict(sorted(counts.items())), "changes": dict(sorted(kinds.items()))},
                "files": [row for row in rows if row["status"] not in ("moved", "unchanged")],
                "moved": [{"file": row["file"], "records": [
                    {"old": record["old"]["at"], "new": record["new"]["at"],
                     **({"guards_not_determined": True} if "guards_not_determined" in record else {})}
                    for record in row["records"] if record["moved"]]}
                    for row in rows if row["status"] == "moved"],
                "unchanged": [row["file"] for row in rows if row["status"] == "unchanged"],
                "unchanged_guards_not_determined": [
                    row["file"] for row in rows if row["status"] == "unchanged" and any(
                        "guards_not_determined" in record for record in row["records"])]}


# -------------------------------------------------------- writers and guards


def _assigned(raw: str) -> str:
    """The assignment in a statement; its one-line ``if`` is a guard."""
    text = _LABEL.sub("", raw)
    opening = None if _assignment(text) or ";" in text else _IF.match(text)
    close = _closing(text, opening.end() - 1) if opening else None
    return raw if close is None else text[close + 1:].strip()


def _writer_sites(side: _Side, contexts: bool) -> dict[str, dict[str, list[_Site]]]:
    """Assignments by variable path, then by lowercased procedure."""
    found: dict[str, dict[str, list[_Site]]] = {}
    for path, items in side.index.writer_statements.items():
        by_procedure = found[path] = defaultdict(list)
        for procedure, line, raw in dict.fromkeys((item.procedure, item.line, item.raw) for item in items):
            by_procedure[procedure.lower()].append(side.site(procedure, line, _assigned(raw) if contexts else raw))
    return found


#: How the two statements of a pair were matched when their text or routine changed.
MATCHED_BY = {"changed": "only_one_left", "relocated": "same_text_other_routine"}


class _Statements:
    """Assignments and calls, matched once for both sections that need them."""

    def __init__(self, old: _Side, new: _Side, contexts: bool):
        self.old, self.new, self.contexts = old, new, contexts
        self.guards: list[dict[str, Any]] = []
        self.unpaired: list[dict[str, Any]] = []
        self.unknown: Counter[str] = Counter()
        #: Surroundings of each pair, by what it is, how it was matched, and whether it moved.
        self.pairs: dict[tuple[str, str, bool], Counter[str]] = defaultdict(Counter)
        self.left_over: Counter[str] = Counter()

    def _guard_change(self, of: str, subject: dict[str, str], old: _Site, new: _Site, repeated: bool,
                      matched_by: str = "same_text") -> dict[str, bool] | None:
        differs = _differs(old, new)
        self.pairs[of, matched_by, old.at != new.at][_outcome(differs)] += 1
        if differs is None:
            self.unknown[(new if new.status != "available" else old).procedure] += 1
        elif any(differs.values()):
            self.guards.append({"of": of, **subject, "matched_by": matched_by, **differs,
                                **({"repeated": True} if repeated else {}), "old": old.json(), "new": new.json()})
        return differs

    def tally(self, of: str, matched_by: str, moved: bool | None = None) -> dict[str, int]:
        return _tally(sum((counts for key, counts in self.pairs.items()
                           if key[:2] == (of, matched_by) and moved in (None, key[2])), Counter()))

    def _paired(self, kind: str, path: str, old: _Site, new: _Site, repeated: bool) -> dict[str, Any]:
        """An assignment that changed or went elsewhere, with its surroundings."""
        differs = self._guard_change("assignment", {"variable": path}, old, new, repeated, MATCHED_BY[kind])
        return {"change": kind, "old": old.json(), "new": new.json(), **({"repeated": True} if repeated else {}),
                **({"surroundings": "not_determined"} if differs is None else differs)}

    def _leftover(self, path: str, left: list[tuple[_Site, bool]], right: list[tuple[_Site, bool]]) -> None:
        """Note where an edit of a statement and its condition cannot be ruled out.

        Several statements left in one routine have no defensible pairing. They
        stay removals and additions; this only says their conditions differ.
        """
        self.left_over["removed"] += len(left)
        self.left_over["added"] += len(right)
        for name in dict.fromkeys(item.procedure.lower() for item, _ in left):
            ours, theirs = ([item for item, _ in side if item.procedure.lower() == name] for side in (left, right))
            around = [Counter(item.surroundings for item in side) for side in (ours, theirs)]
            known = all(item.status == "available" for item in [*ours, *theirs])
            if theirs and not (known and around[0] == around[1]):
                self.unpaired.append({"variable": path, "procedure": ours[0].procedure, "surroundings":
                                      "differ" if known else "not_determined",
                                      "old": [item.json() for item in ours], "new": [item.json() for item in theirs]})

    def writers(self, variable: str = "", procedure: str = "") -> dict[str, Any]:
        wanted = field_path(variable) or variable.strip().lower()
        procedure = procedure.strip().lower()
        before, after = _writer_sites(self.old, self.contexts), _writer_sites(self.new, self.contexts)
        rows = []
        scopes: dict[str, Counter[str]] = defaultdict(Counter)
        for path in sorted(before.keys() | after.keys()):
            if wanted and path != wanted and not path.startswith(f"{wanted}%"):
                continue
            ours, theirs = before.get(path, {}), after.get(path, {})
            changes: list[dict[str, Any]] = []
            left: list[tuple[_Site, bool]] = []
            right: list[tuple[_Site, bool]] = []
            for name in sorted(ours.keys() | theirs.keys()):
                pairs, gone, came, repeated = _pair(ours.get(name, []), theirs.get(name, []))
                for old, new, twice in pairs:
                    if procedure and name != procedure:
                        continue
                    self._guard_change("assignment", {"variable": path}, old, new, twice)
                if len(gone) == len(came) == 1 and gone[0].key != came[0].key:
                    if not procedure or name == procedure:
                        changes.append(self._paired("changed", path, gone[0], came[0], repeated))
                else:
                    left += [(item, repeated) for item in gone]
                    right += [(item, repeated) for item in came]
            changes += [self._paired("relocated", path, old, new, False) for old, new in self._relocated(left, right)
                        if not procedure or procedure in (old.procedure.lower(), new.procedure.lower())]
            left, right = ([entry for entry in side if not procedure or entry[0].procedure.lower() == procedure]
                           for side in (left, right))
            self._leftover(path, left, right)
            for kind, side_name, items in (("removed", "old", left), ("added", "new", right)):
                changes += [{"change": kind, side_name: item.json(), **({"repeated": True} if repeated else {})}
                            for item, repeated in items]
            if not changes:
                continue
            found = {side.scope(item[name]["procedure"], path) for item in changes
                     for name, side in (("old", self.old), ("new", self.new)) if name in item}
            scope = next(iter(found)) if len(found) == 1 else "mixed"
            for item in changes:
                scopes["shared" if scope in ("shared", "mixed") else scope][item["change"]] += 1
            rows.append({"variable": path, "scope": scope, "changes": changes, **(
                {"downstream": _downstream(self.old, self.new, path)} if scope in ("shared", "mixed") else {})})
        by_line = {name: self.tally("assignment", "same_text", moved) for name, moved in (("same_line", False), ("moved", True))}
        return {"summary": {"variables": len(rows), "matched_same_line": by_line["same_line"]["total"],
                            "matched_moved": by_line["moved"]["total"],
                            # The same text only. What surrounds it is one of SURROUNDINGS, and they add up to the total.
                            "matched_surroundings": by_line if self.contexts else None,
                            "changes": {scope: dict(sorted(counts.items())) for scope, counts in sorted(scopes.items())}},
                "variables": rows}

    def _relocated(self, left: list[tuple[_Site, bool]], right: list[tuple[_Site, bool]]) -> list[tuple[_Site, _Site]]:
        """A statement whose routine went away or is new, found in another one.

        Between two routines both versions have, a statement leaving one and
        appearing in the other stays a removal and an addition.
        """
        rows = []
        for entry in list(left):
            old = entry[0]
            matches = [item for item in right if item[0].key == old.key]
            if len(matches) != 1 or sum(item[0].key == old.key for item in left) != 1:
                continue
            new = matches[0][0]
            if self.new.index.procedure(old.procedure) and self.old.index.procedure(new.procedure):
                continue
            left.remove(entry)
            right.remove(matches[0])
            rows.append((old, new))
        return rows

    def calls(self, procedure: str = "") -> list[dict[str, Any]]:
        """Match calls by caller and callee; return those whose number changed."""
        def sites(side: _Side) -> dict[tuple[str, str], list[_Site]]:
            found: dict[tuple[str, str], list[_Site]] = defaultdict(list)
            for proc in side.index.procedures.values():
                for site in dict.fromkeys(proc.called_at):
                    caller, _, line = site.rpartition(":")
                    if line.isdigit():
                        found[caller.lower(), proc.name.lower()].append(
                            side.site(caller, int(line), f"call {proc.name}", ""))
            return found

        before, after = sites(self.old), sites(self.new)
        unmatched = []
        for caller, callee in sorted(before.keys() | after.keys()):
            if procedure and procedure.strip().lower() not in (caller, callee):
                continue
            pairs, gone, came, _ = _pair(before.get((caller, callee), []), after.get((caller, callee), []))
            for old, new, twice in pairs:
                self._guard_change("call", {"caller": caller, "callee": callee}, old, new, twice)
            if gone or came:
                unmatched.append({"caller": caller, "callee": callee, "removed": [item.json() for item in gone],
                                  "added": [item.json() for item in came]})
        return unmatched

    def _conditions(self) -> list[dict[str, Any]]:
        """The changes by the condition or loop that changed.

        One edited ``if`` surrounds every statement beneath it, so a hundred
        statement rows are often one edit. This is the edit.
        """
        groups: dict[tuple, dict[str, Any]] = {}
        for item in self.guards:
            for name in ("guards", "loops"):
                if not item[f"{name}_changed"]:
                    continue
                before, after = ([re.sub(r" \(line \d+\)$", "", text) for text in item[side][name]] for side in ("old", "new"))
                gone = [text for text in before if spelled(text) not in map(spelled, after)]
                came = [text for text in after if spelled(text) not in map(spelled, before)]
                if not gone and not came:  # the same ones, nested another way
                    gone, came = before, after
                key = (item["old"]["procedure"].lower(), item["new"]["procedure"].lower(), name, tuple(map(spelled, gone)), tuple(map(spelled, came)))
                group = groups.setdefault(key, {
                    "procedure": item["new"]["procedure"], "what": name, "old": gone, "new": came,
                    "first_at": {"old": item["old"]["at"], "new": item["new"]["at"]},
                    **({"old_procedure": item["old"]["procedure"]} if key[0] != key[1] else {}),
                    "statements": 0, "statements_also_changed": 0})
                group["statements"] += 1
                group["statements_also_changed"] += item["matched_by"] == "only_one_left"
        return sorted(groups.values(), key=lambda item: (item["procedure"].lower(), item["first_at"]["new"]))

    def guard_report(self, calls: list[dict[str, Any]]) -> dict[str, Any]:
        conditions = self._conditions()
        return {"summary": {
                    "distinct_condition_changes": len(conditions),
                    "pairs": {of: {how: self.tally(of, how) for how in matched} for of, matched in (
                        ("assignment", ("same_text", *MATCHED_BY.values())), ("call", ("same_text",)))},
                    "not_determined": sum(self.unknown.values()),
                    "unpaired": {"removed": self.left_over["removed"], "added": self.left_over["added"],
                                 "groups_whose_surroundings_may_have_changed": len(self.unpaired)},
                    "calls_added_or_removed": len(calls)},
                "conditions": conditions, "changes": self.guards, "unpaired": self.unpaired, "calls": calls,
                "not_determined": {"reason": "the statement shares its line with others, its routine's control flow "
                                             "was not resolved, or part of it depends on the preprocessor or an include", "by_procedure": dict(sorted(self.unknown.items()))}}


# ----------------------------------------------------------------- operators


def _effect_rows(effects: FunctionEffects) -> dict[str, dict[str, Any]]:
    file = effects.function.file
    return {item.name.lower(): {
        "field": item.name, "status": item.status, "operations": item.operations, "default": item.initial,
        "details": list(dict.fromkeys(entry.detail for entry in item.assignments if entry.detail)),
        "assignments": [{"at": f"{file}:{entry.line}", "statement": entry.statement} for entry in item.assignments],
    } for item in effects.fields}


def _effect_key(row: dict[str, Any]) -> tuple:
    return (row["status"], row["operations"], row["details"], [spelled(item["statement"]) for item in row["assignments"]])


def _function(side: _Side, name: str) -> dict[str, Any]:
    facts = side.index.operators
    assert facts is not None
    item = facts.functions[name]
    bound = facts.interfaces_of(name)
    return {"function": item.name, "at": f"{item.file}:{item.line}-{item.end_line}",
            "operators": sorted({entry.operator for entry in bound}),
            "calls": [side.at(use.procedure, use.line) for use in facts.uses_of(name)]}


def _compare_operators(old: _Side, new: _Side, procedure: str = "") -> dict[str, Any]:
    ours, theirs = old.index.operators, new.index.operators
    assert ours is not None and theirs is not None
    wanted = procedure.strip().lower()

    def chosen(name: str) -> bool:
        return not wanted or wanted == name or any(
            use.procedure.lower() == wanted for facts in (ours, theirs) for use in facts.uses_of(name))

    names = sorted(name for name in ours.functions.keys() | theirs.functions.keys() if chosen(name))
    functions, findings = [], []
    totals: Counter[str] = Counter()
    for name in names:
        rows: list[dict[str, tuple[str, dict[str, Any]]]] = []
        for side, facts in ((old, ours), (new, theirs)):
            effects = function_effects(side.index, name) if name in facts.functions else None
            rows.append({} if effects is None else {
                (item["kind"], item["field"].lower()): item for item in effects_json(side.index, effects)["findings"]})
        for key in sorted(rows[0].keys() | rows[1].keys()):
            left, right = rows[0].get(key), rows[1].get(key)
            if left and right and left["disposition"] == right["disposition"]:
                continue
            findings.append({
                "change": "disposition" if left and right else "added" if right else "removed",
                "function": name, "kind": key[0], "field": (right or left or {})["field"],
                **{side: {"disposition": item["disposition"], "message": item["message"], "evidence": item["evidence"]}
                   for side, item in (("old", left), ("new", right)) if item}})
        if name not in theirs.functions or name not in ours.functions:
            kind = "removed" if name in ours.functions else "added"
            functions.append({"change": kind, **_function(old if kind == "removed" else new, name)})
            totals[kind] += 1
            continue
        a, b = function_effects(old.index, name), function_effects(new.index, name)
        assert a is not None and b is not None
        before, after = _effect_rows(a), _effect_rows(b)
        fields = []
        for part in sorted(before.keys() | after.keys()):
            left, right = before.get(part), after.get(part)
            if left and right:
                if _effect_key(left) == _effect_key(right) and _same_value(left["default"], right["default"]):
                    continue
                same = _effect_key(left)[:3] == _effect_key(right)[:3]
                # "unknown" is where the reading of the function stopped, not something it does.
                kind = "not_determined" if "unknown" in (left["status"], right["status"]) else "effect" if not same else (
                    "statement" if _effect_key(left)[3] != _effect_key(right)[3] else "default")
            else:
                kind = "field_added" if right else "field_removed"
            fields.append({"change": kind, "field": (right or left or {})["field"],
                           **({"old": left} if left else {}), **({"new": right} if right else {})})
        signature = [[item.function.arguments, item.function.result_type, sorted(set(item.operators)), item.notes]
                     for item in (a, b)]
        body = [[spelled(text) for _, text in item.function.body] for item in (a, b)]
        if not fields and signature[0] == signature[1]:
            totals["text_only" if body[0] != body[1] else "moved"
                   if (a.function.file, a.function.line) != (b.function.file, b.function.line) else "unchanged"] += 1
            continue
        settled = any(item["change"] != "not_determined" for item in fields) or signature[0][:3] != signature[1][:3]
        totals["changed" if settled else "not_determined"] += 1
        row = {"change": "changed" if settled else "not_determined", "function": b.function.name, "old": _function(old, name), "new": _function(new, name),
               "fields": fields}
        if signature[0] != signature[1]:
            row["signature"] = {side: {"arguments": [list(pair) for pair in item[0]], "result": item[1],
                                       "operators": item[2], "notes": item[3]}
                                for side, item in zip(("old", "new"), signature)}
        records = sorted({path for use in theirs.uses_of(name) if use.target and (path := field_path(use.target))})
        row["downstream"] = {"label": PREDICTED, "basis": "records the new source combines with this function",
                             "records": records}
        functions.append(row)

    def sites(side: _Side, uses: Iterable[OperatorUse]) -> tuple[dict[str, list[_Site]], dict[tuple, OperatorUse]]:
        found: dict[str, list[_Site]] = defaultdict(list)
        table: dict[tuple, OperatorUse] = {}
        for use in uses:
            text = f"{use.target + ' = ' if use.target else ''}{use.left or ''} {use.operator} {use.right}".strip()
            site = side.site(use.procedure, use.line, text, f"{use.role}:{spelled(text)}")
            found[use.procedure.lower()].append(site)
            table[use.procedure.lower(), use.line, site.key] = use
        return found, table

    use_rows, matched = [], Counter()
    before_sites, before_uses = sites(old, ours.uses)
    after_sites, after_uses = sites(new, theirs.uses)
    for name in sorted(before_sites.keys() | after_sites.keys()):
        if wanted and name != wanted:
            continue
        pairs, gone, came, repeated = _pair(before_sites.get(name, []), after_sites.get(name, []))
        for left, right, _ in pairs:
            matched["moved" if left.at != right.at else "unmoved"] += 1
            a, b = before_uses[name, left.line, left.key], after_uses[name, right.line, right.key]
            if (a.function or "").lower() != (b.function or "").lower():
                use_rows.append({
                    "change": "resolves_differently" if a.resolved and b.resolved else "not_determined",
                    "old": {**left.json(), "function": a.function or f"unresolved: {a.reason}"},
                    "new": {**right.json(), "function": b.function or f"unresolved: {b.reason}"}})
        for kind, side_name, items, table in (("removed", "old", gone, before_uses), ("added", "new", came, after_uses)):
            for item in items:
                use = table[name, item.line, item.key]
                use_rows.append({"change": kind, side_name: {
                    **item.json(), "function": use.function or f"unresolved: {use.reason}"},
                    **({"repeated": True} if repeated else {})})
    return {"summary": {"functions": dict(sorted(totals.items())),
                        "field_changes": dict(sorted(Counter(
                            field["change"] for item in functions for field in item.get("fields", ())).items())),
                        "uses": dict(sorted(Counter(item["change"] for item in use_rows).items())),
                        "uses_matched": dict(sorted(matched.items())),
                        "findings": dict(sorted(Counter(item["change"] for item in findings).items()))},
            "functions": functions, "uses": use_rows, "findings": findings,
            "findings_note": "Findings are places to read, not model errors; see swatplus-operators."}


# ------------------------------------------------------------- comparability


def _format(index: SourceIndex) -> int | None:
    try:
        return int(index.provenance.format_version)
    except (TypeError, ValueError):
        return None


def comparability(old: SourceIndex, new: SourceIndex) -> dict[str, Any]:
    """Which sections these two sets of facts can answer, and why not the rest."""
    formats = (_format(old), _format(new))
    parsers = (old.provenance.parser_commit, new.provenance.parser_commit)
    low = min(formats) if None not in formats else 0
    named = f"index formats {old.provenance.format_version} and {new.provenance.format_version}"
    notes, shared = [], []
    if parsers[0] != parsers[1]:
        shared.append(f"the facts come from different parsers ({parsers[0] or 'unknown'} and "
                      f"{parsers[1] or 'unknown'}), so a difference may be the parser's")
    elif parsers[0] is None:
        shared.append("neither set of facts records its parser, so a difference may be the parser's")
    if formats[0] != formats[1]:
        shared.append(f"{named} differ, so a difference may come from how the facts were built")
    if old.provenance.source_fingerprint == new.provenance.source_fingerprint:
        notes.append("Both sets of facts have the same source fingerprint: this is one version compared with itself.")
    for name, index in (("old", old), ("new", new)):
        for item in index.scanner_warnings:
            notes.append(f"Scanner warning in the {name} source, {item.file}:{item.line}: {item.message}")
    sections: dict[str, dict[str, Any]] = {}

    def section(name: str, blocked: list[str], partly: list[str]) -> None:
        reasons = [*blocked, *partly, *shared]
        sections[name] = {"status": NOT_COMPARED if blocked else PARTIAL if partly or shared else COMPARED,
                          "reasons": reasons}

    def needs(minimum: int, what: str) -> list[str]:
        return [] if low >= minimum else [f"{named}: {what} needs format {minimum} on both sides"]

    section("inputs", needs(_FIELD_DECLARATIONS, "column types and repeats"),
            [*needs(_LINKS, "links between files"), *needs(_CONTEXTS, "conditions around a read")])
    without = [name for name, index in (("old", old), ("new", new)) if index.writers and not index.writer_statements]
    sidecar = [f"the {' and '.join(without)} facts carry no statements (swatplus-rhs.json)"] if without else []
    uneven = needs(LOGICAL_IF_WRITER_FORMAT, "one-line IF assignments")
    missing = sum(len({site for sites in index.writers.values() for site in sites}
                      - {f"{item.procedure}:{item.line}" for items in index.writer_statements.values() for item in items})
                  for index in (old, new)) if not without else 0
    section("writers", [*sidecar, *uneven],
            [*([f"{missing} assignment sites have no stored statement"] if missing else []),
             *([] if low >= NESTED_TARGET_WRITER_FORMAT else [
                 f"{named}: assignments with brackets inside a subscript need format {NESTED_TARGET_WRITER_FORMAT}; an "
                 "older side leaves them out, so one may show as added or removed, or not at all"])])
    contexts = needs(_CONTEXTS, "conditions and loops around a statement")
    section("guards", [*sidecar, *contexts], [])
    absent = [name for name, index in (("old", old), ("new", new)) if index.operators is None]
    section("operators", needs(_OPERATORS, "whole-record operators") or (
        [f"the {' and '.join(absent)} facts hold no operators"] if absent else []), [])
    return {"same_parser": parsers[0] == parsers[1] and parsers[0] is not None,
            "same_index_format": formats[0] == formats[1], "sections": sections, "notes": notes}


#: What says which source, read by which parser into which format, a report is about.
IDENTITY = ("source_fingerprint", "source_commit", "parser_commit", "index_format")


def identity_problems(report: dict[str, Any], old: SourceIndex, new: SourceIndex) -> list[str]:
    """Why ``report`` cannot be taken to compare these two indexes, if it cannot.

    Two working trees at one commit differ only in their fingerprint, so every
    part must match. A part missing on either side is a problem too: two
    unknowns are not known to be equal.
    """
    problems = []
    for side, index in (("old", old), ("new", new)):
        stated, actual = report.get(side) or {}, _identity(index)
        for key in IDENTITY:
            if not stated.get(key) or not actual[key]:
                missing = " and ".join(name for name, value in (("report", stated.get(key)), ("index", actual[key])) if not value)
                problems.append(f"the {side} {key} is not known to the {missing}")
            elif stated[key] != actual[key]:
                problems.append(f"the {side} {key} is {stated[key]} in the report and {actual[key]} in the index")
    for key, value in (("comparison_format", COMPARISON_FORMAT), ("layout_format", LAYOUT_FORMAT)):
        if report.get(key) != value:
            problems.append(f"the report has {key} {report.get(key)}, not {value}")
    return problems


def _identity(index: SourceIndex) -> dict[str, Any]:
    item = index.provenance
    return {"source_commit": item.source_commit, "source_version": item.source_describe,
            "source_fingerprint": item.source_fingerprint, "source_path": item.source_path,
            "parser_commit": item.parser_commit, "index_format": item.format_version, "generated_at": item.generated_at,
            "compile_status": item.compile_status}


def compare_indexes(old: SourceIndex, new: SourceIndex, *, sections: Iterable[str] = SECTIONS, file: str = "",
                    variable: str = "", procedure: str = "", allow_parser_mismatch: bool = False) -> dict[str, Any]:
    """Compare two versions; every filter narrows the sections it applies to.

    ``file`` narrows ``inputs``, ``variable`` narrows ``writers`` and the
    assignments in ``guards``, ``procedure`` narrows ``writers``, ``guards``
    and ``operators``. Facts from different parsers are not compared unless
    ``allow_parser_mismatch``, and every section is then ``partial``.
    """
    chosen = list(dict.fromkeys(sections))
    unknown = sorted(set(chosen) - set(SECTIONS))
    if unknown:
        raise ValueError(f"unknown section {', '.join(unknown)}; choose from {', '.join(SECTIONS)}")
    basis = comparability(old, new)
    if not basis["same_parser"] and not allow_parser_mismatch:
        for item in basis["sections"].values():
            item["status"] = NOT_COMPARED
        basis["notes"].insert(0, "Rebuild both sets of facts with one parser, or allow the mismatch explicitly.")
    basis["sections"] = {name: basis["sections"][name] for name in SECTIONS if name in chosen}
    report: dict[str, Any] = {
        "comparison_format": COMPARISON_FORMAT, "tamandua_version": __version__, "layout_format": LAYOUT_FORMAT,
        "old": _identity(old), "new": _identity(new), "comparability": basis,
        "scope": {key: value for key, value in (("file", file), ("variable", variable), ("procedure", procedure)) if value}}
    usable = {name for name, item in basis["sections"].items() if item["status"] != NOT_COMPARED}
    ours, theirs = _Side(old), _Side(new)
    if usable:
        report["procedures"] = {
            "added": sorted(new.procedures.keys() - old.procedures.keys()),
            "removed": sorted(old.procedures.keys() - new.procedures.keys())}
    contexts = min(_format(old) or 0, _format(new) or 0) >= _CONTEXTS
    if "inputs" in usable:
        links = min(_format(old) or 0, _format(new) or 0) >= _LINKS
        report["inputs"] = _InputComparison(_Inputs(ours, links), _Inputs(theirs, links), links).report(file)
    if usable & {"writers", "guards"}:
        statements = _Statements(ours, theirs, contexts)
        writers = statements.writers(variable, procedure)
        if "writers" in usable:
            report["writers"] = writers
        if "guards" in usable:
            report["guards"] = statements.guard_report([] if variable else statements.calls(procedure))
    if "operators" in usable:
        report["operators"] = _compare_operators(ours, theirs, procedure)
    for name in chosen:
        report.setdefault(name, None)
    report["limits"] = list(LIMITS)
    return report


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_side(path: Path, expected_commit: str = "") -> tuple[SourceIndex, dict[str, Any]]:
    """A facts file and the identity of its bytes, checked against a commit."""
    index = load_snapshot(path)
    commit = index.provenance.source_commit or ""
    if expected_commit and not (len(expected_commit) >= 7 and commit.lower().startswith(expected_commit.lower())):
        raise IndexError_(f"{path} was built from {commit or 'an unknown commit'}, not {expected_commit}")
    sidecar = rhs_path_for(path)
    return index, {"path": str(path), "sha256": _digest(path), "rhs_sha256": _digest(sidecar) if sidecar.is_file() else None}


def compare_facts(old: Path, new: Path, *, expect_old: str = "", expect_new: str = "", **options: Any) -> dict[str, Any]:
    """:func:`compare_indexes` on two facts files, recording exactly which."""
    before, first = load_side(old, expect_old)
    after, second = load_side(new, expect_new)
    report = compare_indexes(before, after, **options)
    report["old"]["facts"], report["new"]["facts"] = first, second
    return report
