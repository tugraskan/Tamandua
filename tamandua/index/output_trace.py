"""Trace a printed output column upstream to the computations that feed it.

    python -m tamandua.index.output_trace hru_nb_day.txt --column denit --source swatplus
    python -m tamandua.index.output_trace hru_nb_yr.txt --column denit --source swatplus --depth 8
    python -m tamandua.index.output_trace --at nut_nminrl.f90:201 --variable "soil1(j)%mn(k)%no3" --source swatplus

:mod:`~tamandua.index.output_columns` finds the ``WRITE`` item under the label.
From there two things alternate:

``nodes``  a value at the place it is read: the variable, its declaration, and
           ``set_by``, the statements that can have set it, each ``proven`` or
           ``candidate`` with the reasons for doubt;
``steps``  one such statement: its role (``reset``, ``constant``, ``copy``,
           ``unchanged``, ``accumulate``, ``scale``, ``set``, ``update``,
           ``input``, ``argument``, ``call`` ...), its signed terms with their
           factors, the guards around it, and the nodes it reads.

``proven`` is a statement about the source: whenever the read runs, that
assignment has run last. It never says that a run got there. Lines are read only
from a checkout whose fingerprint matches the facts.

The walk is bounded in depth, breadth and steps. What it did not follow is in
``frontier``, and each row there says how to carry on. The answer is JSON; exit
status 0 means there is an answer, so read ``status``. 1 means the facts hold
nothing for that file or label, and 2 that the request was wrong.
"""

from __future__ import annotations

import argparse
import heapq
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tamandua.index.build import IndexError_, SourceIndex, field_path
from tamandua.index.layouts import _file_layout, declared_extents
from tamandua.index.layouts_cli import _load
from tamandua.index.names import MODULE_VARIABLE
from tamandua.index.output_columns import AMBIGUOUS, CONFLICT, NOT_FOUND, RESOLVED, trace_output_column
from tamandua.index.output_trace_flow import Definition, Flow, Frames, Reach, Spot, Value
from tamandua.index.output_trace_terms import Computed, Element, Part, Terms, element_of, number, path_of, spell
from tamandua.index.pinned import DEFAULT_LIMIT, MAX_LIMIT, PinnedSource, Scope, Unverifiable, paged, pin

OUTPUT_TRACE_FORMAT = "1"
TRACED, BOUNDED, UNCERTAIN = "traced", "bounded", "uncertain"
SECTIONS = ("roots", "nodes", "steps", "inputs", "ends", "frontier", "gaps", "dropped")

DEFAULT_DEPTH, MAX_DEPTH = 6, 30
DEFAULT_WRITERS, MAX_WRITERS = 6, 100
DEFAULT_STEPS, MAX_STEPS = 60, 1000
DEFAULT_BYTES, MIN_BYTES = 100_000, 4_000

LIMITS = [
    "Static source evidence. `proven` means that assignment is the last one before the read whenever the read runs. "
    "Nothing here shows that a run got there, or a value.",
    "`candidate` means the assignment may supply the value. The order of calls between routines is not followed.",
    "Guards are shown and not evaluated, and the variables they test are not traced. To trace one, pass its line and "
    "text to --at and --variable.",
    "Units are the text of declaration comments, compared as written and never converted.",
    "Two arguments naming one variable, ENTRY, GOTO, EQUIVALENCE and COMMON are not resolved. In a routine with a "
    "jump nothing is proven. The order in which pointers are associated is not followed.",
    "Subscripts are compared as text or literal numbers. Two branches of an IF that both assign a value are both "
    "candidates, and so is an assignment above that IF, although the branches together replace it.",
]
#: SWAT+ keeps the calendar in one record of this type. Tests on it mark period ends.
TIME_TYPE = "time_current"
#: How much further away a definition counts as being, so strong links are followed first.
_COST = {"before": 1, "loop": 1, "call": 1, "argument": 1, "input": 1, "default": 1, "earlier_call": 3, "other_routine": 3}
_AT = re.compile(r"([^:\n]+):(\d{1,9})\Z")


@dataclass
class _Node:
    ident: str
    value: Value
    depth: int
    cost: int
    skip: int = 0
    set_by: list[tuple[str, Reach]] = field(default_factory=list)


@dataclass
class _Step:
    ident: str
    definition: Definition
    computed: Computed
    #: The node each read leads to.
    nodes: dict[Any, str] = field(default_factory=dict)
    role: str = ""
    basis: str = ""
    sets: Element = ()
    unit: str | None = None


class _Walk:
    """The bounded walk from the values a WRITE prints to what they are computed from."""

    def __init__(self, pinned: PinnedSource, depth: int, writers: int, steps: int):
        self.pinned, self.index = pinned, pinned.index
        self.flow, self.terms = Flow(pinned), Terms(pinned)
        self.depth, self.writers, self.max_steps = depth, writers, steps
        self.nodes: dict[tuple, _Node] = {}
        self.by_id: dict[str, _Node] = {}
        self.steps: dict[tuple, _Step] = {}
        self.frontier: list[dict[str, Any]] = []
        self._values: dict[Spot, Value] = {}
        self._queue: list[tuple[int, int, str]] = []

    def node(self, spot: Spot, depth: int = 0, cost: int = 0, skip: int = 0) -> _Node:
        if spot not in self._values:
            self._values[spot] = self.flow.value(spot)
        value = self._values[spot]
        if value.key not in self.nodes:
            node = _Node(f"n{len(self.nodes) + 1}", value, depth, cost, skip)
            self.nodes[value.key] = self.by_id[node.ident] = node
            heapq.heappush(self._queue, (cost, len(self.nodes), node.ident))
        return self.nodes[value.key]

    def run(self) -> None:
        while self._queue:
            node = self.by_id[heapq.heappop(self._queue)[2]]
            reaches = node.value.reaches[node.skip:]
            if not reaches:
                continue
            if node.depth >= self.depth:
                self._stop(node, "depth", 0)
                continue
            for number_, reach in enumerate(reaches):
                if number_ >= self.writers:
                    self._stop(node, "writers", number_)
                    break
                step = self.steps.get(reach.definition.key)
                if step is None:
                    if len(self.steps) >= self.max_steps:
                        self._stop(node, "steps", number_)
                        break
                    step = self._step(node, reach)
                node.set_by.append((step.ident, reach))

    def _stop(self, node: _Node, why: str, done: int) -> None:
        spot, left = node.value.spot, node.value.reaches[node.skip + done:]
        scope = self.pinned.scope(spot.procedure)
        row: dict[str, Any] = {
            "node": node.ident, "variable": spell(spot.element), "reason": why, "not_followed": len(left),
            "set_at": [_at(self, item.definition) for item in left[:5]],
            "continue": {"at": f"{scope.file}:{spot.line}", "variable": spell(spot.element),
                         "skip_writers": node.skip + done}}
        if spot.frames:
            row["continue_loses"] = "the call this was reached through; every caller is then considered"
        self.frontier.append(row)

    # -------------------------------------------------------------- one step

    def _step(self, node: _Node, reach: Reach) -> _Step:
        made = reach.definition
        step = _Step(f"s{len(self.steps) + 1}", made, Computed("", ()), sets=made.target + made.suffix,
                     unit=node.value.info.get("unit"))
        self.steps[made.key] = step
        cost = node.cost + _COST[reach.how]
        scope = self.pinned.scope(made.procedure)
        if made.kind in ("assign", "pointer"):
            step.computed = self.terms.compute(scope, made.line, made.target, made.expression, made.suffix)
            step.role = step.computed.role if made.kind == "assign" else "pointer"
        elif made.kind == "argument":
            step.computed = Computed("argument", self.terms.expression(scope, made.line, made.expression, made.suffix))
            step.role = "argument"
        elif made.kind == "call":
            step.role = "call"
            step.nodes["exit"] = self.node(self.flow.enter(made), node.depth + 1, cost).ident
        else:
            step.role = {"default": "declared_default"}.get(made.kind, made.kind)
        for read in dict.fromkeys([*(read for part in step.computed.parts for read in part.reads), *step.computed.prior]):
            try:
                spot = self.flow.follow(read, made.frames)
            except Unverifiable:
                continue
            step.nodes[read] = self.node(spot, node.depth + 1, cost).ident
        if step.role == "copy":
            source = self.by_id[next(iter(step.nodes.values()))].value if step.nodes else None
            only = source.reaches[0].definition if source and len(source.reaches) == 1 else None
            if only and only.kind in ("default", "parameter") and number(only.expression) == 0:
                step.role = "reset"
                step.basis = f"nothing assigns {spell(source.spot.element)}, and its declared value is {only.expression}"
        return step


def _at(walk: _Walk, made: Definition) -> str:
    proc = walk.index.procedure(made.procedure)
    if made.kind in ("default", "parameter"):
        return "declaration"
    return f"{proc.path if proc else made.procedure}:{made.line}"


# --------------------------------------------------------------------- report

def _called(walk: _Walk, frames: Frames) -> list[str]:
    return [f"{walk.pinned.scope(item.caller).file}:{item.line} calls {item.callee}" for item in frames]


def _node_json(walk: _Walk, node: _Node) -> dict[str, Any]:
    value, spot = node.value, node.value.spot
    scope = walk.pinned.scope(spot.procedure)
    row: dict[str, Any] = {"id": node.ident, "variable": spell(spot.element), "path": path_of(spot.element)}
    row["first_read_at"] = f"{scope.file}:{spot.line}" + (f" (end of {scope.proc.name})" if spot.at_exit else "")
    if value.problem:
        return {**row, "unsettled": value.problem}
    row["kind"], row["declared_in"] = value.binding.kind, value.binding.owner
    row.update({key: item for key, item in value.info.items() if key != "declaration"})
    if spot.frames:
        row["through"] = _called(walk, spot.frames)
    if value.unset and "initial" in value.info:
        row["may_still_hold_initial"] = True
    row["set_by"] = [{"step": ident, "role": _step_of(walk, ident).role, "link": reach.link, "how": reach.how,
                      **({"doubts": list(reach.doubts)} if reach.doubts else {})} for ident, reach in node.set_by]
    left = len(value.reaches) - len(node.set_by)
    if left:
        row["not_followed"] = left
    if value.dropped:
        row["dropped"] = {key: len(items) for key, items in value.dropped.items()}
    return row


def _step_of(walk: _Walk, ident: str) -> _Step:
    return list(walk.steps.values())[int(ident[1:]) - 1]


def _guards(walk: _Walk, scope: Scope, line: int) -> dict[str, Any]:
    """What surrounds a line, as written, and which of it tests the calendar."""
    status, regions, _ = walk.index.context_at(scope.proc.name, line)
    rows = []
    period: dict[str, str] = {}
    for region in regions:
        text = f"{region.line}: {region.statement}"
        if region.prior_tests_false:
            text += f" [not: {'; '.join(f'{item.line}: {item.statement}' for item in region.prior_tests_false)}]"
        rows.append(text)
        for root, name in re.findall(r"(?<![%\w])([a-z_]\w*)\s*%\s*([a-z_]\w*)", region.statement, re.IGNORECASE):
            binding = walk.pinned.names.resolve(scope, root)
            if binding.kind == MODULE_VARIABLE and TIME_TYPE in (binding.vartype or "").lower():
                info = walk.flow.tables.info(binding, ((root.lower(), None), (name.lower(), None)))
                period[f"{root}%{name}".lower()] = info.get("meaning", "not documented")
    row: dict[str, Any] = {"guards": rows} if rows else {}
    if status != "available":
        row["guards_status"] = status
    if period:
        row["period_tests"] = period
    return row


def _unit(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _units(walk: _Walk, step: _Step) -> dict[str, Any]:
    """Declared units of the target and of each plain term. A product is not compared."""
    plain = [(part, walk.by_id[step.nodes[part.reads[0]]].value.info.get("unit"))
             for part in step.computed.parts if part.plain and part.reads[0] in step.nodes]
    if step.role not in ("copy", "accumulate", "set", "argument") or not plain or not _unit(step.unit):
        return {}
    differ = [{"term": part.text, "unit": unit} for part, unit in plain if _unit(unit) and _unit(unit) != _unit(step.unit)]
    return {"units_differ": {"target_unit": step.unit, "terms": differ,
                              "note": "declared text differs; whether a conversion is missing is not decided"}} \
        if differ else {}


def _part_json(step: _Step, part: Part) -> dict[str, Any]:
    row: dict[str, Any] = {"sign": part.sign, "term": part.text}
    if part.factors:
        row["factors"] = [f"{operator} {text}" for operator, text in part.factors]
    nodes = list(dict.fromkeys(step.nodes[read] for read in part.reads if read in step.nodes))
    if nodes:
        row["reads"] = nodes
    if part.problem:
        row["problem"] = part.problem
    if part.via:
        row["via"] = [dict(item) for item in part.via]
    return row


def _step_json(walk: _Walk, step: _Step) -> dict[str, Any]:
    made = step.definition
    row: dict[str, Any] = {"id": step.ident, "role": step.role, "sets": spell(step.sets), "at": _at(walk, made)}
    if made.kind in ("default", "parameter"):
        return {**row, "value": made.expression, "statement": made.statement}
    row.update(procedure=made.procedure, statement=made.statement)
    if made.kind == "input":
        row["file"] = made.file
    if made.callee:
        row["callee"], row["argument"] = made.callee, made.dummy
    if made.kind == "call":
        row["leaves"] = step.nodes["exit"]
    if step.computed.parts:
        row["terms"] = [_part_json(step, part) for part in step.computed.parts]
    if step.computed.prior:
        row["earlier_value"] = list(dict.fromkeys(step.nodes[read] for read in step.computed.prior if read in step.nodes))
    if step.computed.bounded_by:
        row["bounded_by"] = step.computed.bounded_by
    if step.basis:
        row["basis"] = step.basis
    if made.frames:
        row["through"] = _called(walk, made.frames)
    row.update(_guards(walk, walk.pinned.scope(made.procedure), made.line))
    row.update(_units(walk, step))
    return row


def _is_name(file: str) -> bool:
    """Whether the facts give a file's own name, not the variable that holds it."""
    return not re.search(r"[%()]|^unit_", file)


def _inputs(walk: _Walk) -> list[dict[str, Any]]:
    """Input file columns reached, placed by the file's layout where it has one."""
    layouts: dict[str, Any] = {}
    rows = []
    for step in walk.steps.values():
        made = step.definition
        if made.kind != "input" or not made.file:
            continue
        if made.file not in layouts:
            layouts[made.file] = _file_layout(walk.index, made.file)
        path, at, layout = path_of(step.sets), _at(walk, made), layouts[made.file]
        columns = [{"record": record.role, "position": place, "name": column.name}
                   for record in (layout.records if layout else ()) if record.at == at
                   for place, column in enumerate(record.columns, 1) if column.path == path]
        rows.append({"file": made.file, "path": path, "read_at": at, "step": step.ident, "columns": columns,
                     **({} if columns else {"columns_note": "the facts do not place it in the file"}),
                     **({} if _is_name(made.file) else {"file_note": "the name of this file is set at run time"})})
    return rows


def _ends(walk: _Walk) -> list[dict[str, Any]]:
    """Every place a path stops for good, apart from input files."""
    rows: list[dict[str, Any]] = []
    for node in walk.nodes.values():
        if node.value.problem:
            rows.append({"end": "unsettled_name", "node": node.ident, "message": node.value.problem})
        elif not node.value.reaches:
            rows.append({"end": "no_definition", "node": node.ident, "variable": spell(node.value.spot.element)})
    for step in walk.steps.values():
        made = step.definition
        problems = [part for part in step.computed.parts if part.problem]
        for part in problems:
            rows.append({"end": "unresolved_term", "step": step.ident, "at": _at(walk, made), "term": part.text,
                         "message": part.problem})
        if made.kind in ("default", "parameter", "loop_index"):
            rows.append({"end": step.role, "step": step.ident, "variable": spell(step.sets), "value": made.expression})
        elif made.kind in ("assign", "argument") and not step.nodes and not problems:
            rows.append({"end": "constant", "step": step.ident, "at": _at(walk, made), "variable": spell(step.sets),
                         "value": made.expression})
    return rows


def _gaps(walk: _Walk) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for node in walk.nodes.values():
        for gap in node.value.gaps:
            entry = found.setdefault(json.dumps(gap, sort_keys=True, default=str), {**gap, "nodes": []})
            entry["nodes"].append(node.ident)
    return list(found.values())


def _report(walk: _Walk, head: dict[str, Any], roots: list[dict[str, Any]], notes: list[dict[str, Any]], section: str,
            offset: int, limit: int, max_bytes: int) -> dict[str, Any]:
    sections = {
        "roots": roots,
        "nodes": [_node_json(walk, node) for node in walk.nodes.values()],
        "steps": [_step_json(walk, step) for step in walk.steps.values()],
        "inputs": _inputs(walk), "ends": _ends(walk), "frontier": walk.frontier, "gaps": [*notes, *_gaps(walk)],
        "dropped": [{"node": node.ident, "why": why, "at": sorted(set(places))} for node in walk.nodes.values()
                    for why, places in node.value.dropped.items()]}
    links = Counter(reach.link for node in walk.nodes.values() for _, reach in node.set_by)
    made = walk.index.provenance
    watch = [_at(walk, step.definition) for step in walk.steps.values()
             if step.definition.kind == "assign" and step.role != "unresolved"]
    tail = {
        "summary": {"roles": dict(Counter(step.role for step in walk.steps.values())), "links": dict(links),
                    "stopped_by": dict(Counter(row["reason"] for row in walk.frontier))},
        "bounds": {"depth": walk.depth, "writers": walk.writers, "steps": walk.max_steps,
                   "names_checked": walk.flow.work},
        "pointers": {
            "investigator": {"question": "Which of these statements ran, and with what values?",
                             "source_commit": made.source_commit, "source_fingerprint": made.source_fingerprint,
                             "watch": list(dict.fromkeys(watch))[:12]},
            "dataselector": {"question": "What does the dataset hold in these files?",
                             "files": sorted({row["file"] for row in sections["inputs"] if _is_name(row["file"])})}},
        "pin": pin(walk.index), "output_trace_format": OUTPUT_TRACE_FORMAT, "limits": LIMITS}
    status = BOUNDED if walk.frontier else TRACED
    rows = limit
    while True:
        answer = {**head, "status": status, **paged(sections, section, offset, rows), **tail}
        size = len(json.dumps(answer, indent=1).encode())
        if size + 120 <= max_bytes or rows == 1:
            break
        rows = max(1, rows // 2)
    answer["size"] = {"rows_per_section": rows, "max_bytes": max_bytes}
    if size + 120 > max_bytes:
        answer["size"]["over"] = "one row of each section is already more than max_bytes; ask for one section"
    return answer


def _check(depth: int, writers: int, steps: int, section: str, offset: int, limit: int, max_bytes: int) -> None:
    for name, value, low, high in (("depth", depth, 1, MAX_DEPTH), ("writers", writers, 1, MAX_WRITERS),
                                   ("steps", steps, 1, MAX_STEPS), ("limit", limit, 1, MAX_LIMIT),
                                   ("max_bytes", max_bytes, MIN_BYTES, 50_000_000)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be an integer from {low} to {high}")
    if type(offset) is not int:
        raise ValueError("offset must be an integer")
    paged({name: [] for name in SECTIONS}, section, offset, limit)


def _open(index: SourceIndex, source: PinnedSource | Path | str | None) -> PinnedSource:
    pinned = PinnedSource.open(index, source)
    if not index.reads_indexed or not index.writer_statements:
        raise Unverifiable("facts_without_reads", "These facts carry no reads; the RHS sidecar is missing.")
    if index.operators is None:
        raise Unverifiable("facts_without_operators", "These facts predate record operators (index format 9).")
    if index.provenance.writers_missing:
        # A missing writer leaves no gap, so nothing could be called proven, or complete.
        raise Unverifiable("facts_incomplete_writers", f"These facts omit {index.provenance.writers_missing}. Rebuild "
                           "them with swatplus-build (index format 12).")
    return pinned


def trace_output(index: SourceIndex, source: PinnedSource | Path | str | None, file: str, column: str = "",
                 position: int | None = None, *, depth: int = DEFAULT_DEPTH, writers: int = DEFAULT_WRITERS,
                 steps: int = DEFAULT_STEPS, section: str = "", offset: int = 0, limit: int = DEFAULT_LIMIT,
                 max_bytes: int = DEFAULT_BYTES) -> dict[str, Any]:
    """Trace one printed column upstream. ``column`` and ``position`` are those of ``output_column``.

    A column whose place is ambiguous between header columns, or not resolved,
    is not traced: the answer then is what :func:`trace_output_column` says.
    """
    _check(depth, writers, steps, section, offset, limit, max_bytes)
    found = trace_output_column(index, file, column, position)
    head: dict[str, Any] = {"file": file, "column": column or None}
    if position is not None:
        head["asked_position"] = position
    if len(found.get("matches", ())) != 1 or found["status"] not in (RESOLVED, CONFLICT, AMBIGUOUS):
        return {**head, "status": found["status"], "reason": found.get("reason"), "traced": False,
                "column_answer": {key: item for key, item in found.items() if key not in ("file", "column")},
                "pin": pin(index)}
    match = found["matches"][0]
    head["mapping"] = {"status": match["status"], "position": match["position"], "label": match["label"],
                       "header_at": match["header"]["at"], "printed_unit": match["printed_unit"],
                       **({"reason": match["reason"]} if "reason" in match else {})}
    try:
        walk = _Walk(_open(index, source), depth, writers, steps)
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, "traced": False, **problem.json(), "pin": pin(index)}
    roots, notes = [], []
    if match["status"] != RESOLVED:
        notes.append({"gap": "column_mapping", "status": match["status"], "message": match["reason"]})
    for item in match["sources"]:
        for write in item["writes"]:
            row = {"item": item["item"], "written_as": item["written_as"], "at": write["at"],
                   "procedure": write["procedure"], "declared_unit": item.get("declared_unit"),
                   "name_check": item["checks"]["name"]}
            if "label_names" in item:
                row["label_names"] = item["label_names"]["item"]
            roots.append(row)
            _root(walk, row, item, notes)
    walk.run()
    return _report(walk, head, roots, notes, section, offset, limit, max_bytes)


def _root(walk: _Walk, row: dict[str, Any], item: dict[str, Any], notes: list[dict[str, Any]]) -> None:
    """Start at one ``WRITE``: the variable it lists, or every variable of an expression."""
    line = int(row["at"].rpartition(":")[2])
    try:
        scope = walk.pinned.scope(row["procedure"])
    except Unverifiable as problem:
        notes.append({"gap": "write", "at": row["at"], **problem.json()})
        return
    row.update(_guards(walk, scope, line))
    written, path = item["written_as"], item["item"]
    element, whole = element_of(written), field_path(written)
    beneath = path[len(whole) + 1:] if whole and path.startswith(f"{whole}%") else ""
    parts = walk.terms.expression(scope, line, written, tuple((name, None) for name in beneath.split("%") if name))
    for part in parts:
        if part.problem:
            notes.append({"gap": "write_item", "at": row["at"], "term": part.text, "message": part.problem})
    nodes = [walk.node(walk.flow.follow(read, ())) for part in parts for read in part.reads]
    row["nodes"] = list(dict.fromkeys(node.ident for node in nodes))
    if element is None:
        row["terms"] = [{"sign": part.sign, "term": part.text} for part in parts]
    for node in nodes:
        name, subscripts = node.value.spot.element[-1]
        if subscripts is None and declared_extents(node.value.info.get("declaration"), name):
            notes.append({"gap": "element", "at": row["at"], "message": f"{path} is an array. The column shows one "
                          "element, and every element is traced."})


def trace_value(index: SourceIndex, source: PinnedSource | Path | str | None, at: str, variable: str, *,
                skip_writers: int = 0, depth: int = DEFAULT_DEPTH, writers: int = DEFAULT_WRITERS,
                steps: int = DEFAULT_STEPS, section: str = "", offset: int = 0, limit: int = DEFAULT_LIMIT,
                max_bytes: int = DEFAULT_BYTES) -> dict[str, Any]:
    """Trace a variable as read at ``file:line``. A ``frontier`` row gives both.

    At the last line of a routine it is the value the routine ends with.
    """
    _check(depth, writers, steps, section, offset, limit, max_bytes)
    place, element = _AT.match(at.strip()), element_of(variable)
    if place is None:
        raise ValueError("at must be file:line")
    if element is None:
        raise ValueError("variable must be a Fortran variable, with its subscripts if it has any")
    if type(skip_writers) is not int or skip_writers < 0:
        raise ValueError("skip_writers must be a nonnegative integer")
    head: dict[str, Any] = {"at": at, "variable": spell(element)}
    try:
        pinned = _open(index, source)
        name, line = pinned.file(place.group(1)), int(place.group(2))
        inside = []
        for proc in index.procedures.values():
            if name is not None and pinned.file(proc.path) == name:
                scope = pinned.scope(proc.name)
                if scope.start < line <= scope.end:
                    inside.append(scope)
        if not inside:
            raise Unverifiable("unknown_line", f"No procedure in the facts holds {at}.")
        scope = max(inside, key=lambda item: item.start)
        if line != scope.end and not any(item.line == line for item in scope.statements):
            raise Unverifiable("unknown_line", f"No statement of {scope.proc.name} starts at {at}.")
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, "traced": False, **problem.json(), "pin": pin(index)}
    walk = _Walk(pinned, depth, writers, steps)
    node = walk.node(Spot(element, scope.proc.name, line, (), line == scope.end), skip=skip_writers)
    if node.value.problem:
        return {**head, "status": UNCERTAIN, "traced": False, "reason": "unsettled_name", "message": node.value.problem,
                "pin": pin(index)}
    root = {"at": f"{scope.file}:{line}", "procedure": scope.proc.name, "nodes": [node.ident], "statement": "; ".join(
        item.text for item in scope.statements if item.line == line), **_guards(walk, scope, line)}
    if skip_writers:
        root["skipped_writers"] = min(skip_writers, len(node.value.reaches))
    walk.run()
    return _report(walk, head, [root], [], section, offset, limit, max_bytes)


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tamandua.index.output_trace", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", nargs="?", default="", help="output file name as SWAT+ writes it, e.g. hru_nb_day.txt")
    parser.add_argument("--column", default="", help="label as printed, e.g. denit")
    parser.add_argument("--position", type=int, default=None, help="header column counted from 1")
    parser.add_argument("--at", default="", metavar="file:line", help="start at this line instead of at an output file")
    parser.add_argument("--variable", default="", help="with --at: the variable read there, e.g. soil1(j)%%mn(k)%%no3")
    parser.add_argument("--skip-writers", type=int, default=0, help="with --at: pass over this many of its writers")
    parser.add_argument("--source", type=Path, default=None, help="SWAT+ checkout the facts were built from")
    parser.add_argument("--facts", type=Path, default=None, help="facts file from swatplus-build (default: bundled)")
    parser.add_argument("--depth", type=int, default=DEFAULT_DEPTH, help="statements to go back from the WRITE")
    parser.add_argument("--writers", type=int, default=DEFAULT_WRITERS, help="definitions followed for each value")
    parser.add_argument("--steps", type=int, default=DEFAULT_STEPS, help="statements followed in all")
    parser.add_argument("--section", default="", choices=("", *SECTIONS), help="only this section's rows")
    parser.add_argument("--offset", type=int, default=0, help="first row, with --section")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="rows per section")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_BYTES, help="cut rows until the answer fits")
    parser.add_argument("--out", type=Path, default=None, help="write the JSON here (default: standard output)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    bounds = {"depth": args.depth, "writers": args.writers, "steps": args.steps, "section": args.section,
              "offset": args.offset, "limit": args.limit, "max_bytes": args.max_bytes}
    try:
        if bool(args.file) == bool(args.at):
            raise ValueError("give an output file, or --at with --variable")
        if args.at:
            if args.column or args.position is not None:
                raise ValueError("--column and --position go with an output file")
            answer = trace_value(_load(args.facts), args.source, args.at, args.variable,
                                 skip_writers=args.skip_writers, **bounds)
        else:
            if args.variable or args.skip_writers:
                raise ValueError("--variable and --skip-writers go with --at")
            answer = trace_output(_load(args.facts), args.source, args.file, args.column, args.position, **bounds)
        text = json.dumps(answer, indent=1) + "\n"
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8", newline="\n")
    except (IndexError_, OSError, ValueError) as exc:
        parser.exit(2, f"error: {exc}\n")
    return 1 if answer["status"] == NOT_FOUND else 0


if __name__ == "__main__":
    raise SystemExit(main())
