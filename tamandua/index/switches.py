"""One switch: its declared default, its documented options, and the tests on it.

Built around ``bsn_cc%pet``. Three things people run together are kept apart:

``default``     what the declaration assigns before any file is read
``documented``  the codes listed in the comment on the declaration
``observed``    the values the source compares the switch with, each with its line

Where they differ is listed under ``differences``. What a dataset sets, and
which branch ran, are not in the source; ``pointers`` names what DataSelector
and Investigator need to answer those.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tamandua.index.build import (
    _LOGICAL_RE, ModuleVariable, SourceIndex, _top_level, _unparenthesise, field_path, if_condition, path_prefixes,
)
from tamandua.index.context import _classify
from tamandua.index.layouts import _procedure_records
from tamandua.index.names import MODULE_VARIABLE, UNDECLARED, UNRESOLVED, Binding
from tamandua.index.pinned import DEFAULT_LIMIT, PinnedSource, Scope, Unverifiable, paged, pin
from tamandua.index.reads import _DO_WHILE, _LABEL, LogicalStatement, _closing, split_top_level
from tamandua.index.trace import _declarations

DEFAULT_SWITCH = "bsn_cc%pet"
REPORTED, UNCERTAIN = "reported", "uncertain"
SECTIONS = ("documented", "observed", "differences", "other_uses", "assigned", "inputs", "gaps")

LIMITS = [
    "Static source only. It does not say what a dataset sets, or that any test or branch was reached.",
    "Documented options are the coded lines of the comment on the declaration. Manuals are not read.",
    "Only comparisons with integer literals are read as values. Anything else is listed under gaps.",
    "A test on a copy of the switch, or on an argument it was passed as, is not followed; see other_uses.",
    "Checked in detail for bsn_cc%pet only.",
]

_OPTION = re.compile(r"^\s*(-?\d+)\s*(?:[=:]\s*|\s+)(\S.*?)\s*$")
_INTEGER = re.compile(r"[+-]?\d+(?:_\w+)?\Z")
_RELATION = re.compile(r"==|/=|<=|>=|<|>|\.(?:eq|ne|lt|le|gt|ge)\.", re.IGNORECASE)
_SPELLING = {".eq.": "==", ".ne.": "/=", ".lt.": "<", ".le.": "<=", ".gt.": ">", ".ge.": ">="}
_FLIPPED = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}


def _integer(text: str) -> int | None:
    text = re.sub(r"\s+", "", _unparenthesise(text))
    return int(text.partition("_")[0]) if _INTEGER.match(text) else None


def _tests(condition: str, path: str) -> tuple[list[dict[str, Any]], list[str]]:
    """``(relation, value)`` for each comparison of the switch, and the parts not read."""
    condition = _unparenthesise(condition)
    cuts = _top_level(condition, _LOGICAL_RE)
    if cuts:
        tests, unread, start = [], [], 0
        for begin, end in [*cuts, (len(condition), len(condition))]:
            more = _tests(condition[start:begin], path)
            tests, unread, start = tests + more[0], unread + more[1], end
        return tests, unread
    if path not in re.sub(r"\s+", "", _bare(condition)):
        return [], []
    relations = _top_level(condition, _RELATION)
    if len(relations) == 1:
        begin, end = relations[0]
        relation = _SPELLING.get(condition[begin:end].lower(), condition[begin:end])
        left, right = _unparenthesise(condition[:begin]), _unparenthesise(condition[end:])
        for side, other, sign in ((left, right, relation), (right, left, _FLIPPED.get(relation, relation))):
            if field_path(side) == path and (value := _integer(other)) is not None:
                return [{"relation": sign, "value": value}], []
    return [], [condition.strip()]


def _bare(text: str) -> str:
    """Lower case without subscripts, so ``a(i)%b`` contains ``a%b``."""
    previous = None
    text = text.lower()
    while text != previous:
        previous, text = text, re.sub(r"(?<=\w)\s*\([^()]*\)(?=\s*%)", "", text)
    return text


def _case(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The values one ``case (...)`` selects, and the parts that are not literals."""
    text = _LABEL.sub("", text)
    begin = text.index("(")
    tests, unread = [], []
    for part in split_top_level(text[begin + 1:_closing(text, begin)]):
        first, colon, last = part.partition(":")
        low, high = _integer(first), _integer(last)
        if not colon and low is not None:
            tests.append({"relation": "==", "value": low})
        elif colon and (low is not None or not first.strip()) and (high is not None or not last.strip()):
            tests.append({"relation": "range", "from": low, "to": high})
        else:
            unread.append(part)
    return tests, unread


def _branches(pinned: PinnedSource, scope: Scope, header: LogicalStatement) -> tuple[list[dict], list[str], bool, bool]:
    """The ``case`` branches of one ``select case``: rows, unread parts, has default, closed."""
    rows, unread, default, depth = [], [], False, 0
    for item in scope.statements[scope.statements.index(header) + 1:]:
        marker = _classify(item.text)
        kind = marker[0] if marker else ""
        if kind == "select case":
            depth += 1
        elif kind == "end select":
            if depth == 0:
                return rows, unread, default, True
            depth -= 1
        elif depth == 0 and kind in ("case", "case default"):
            tests, left = _case(item.text) if kind == "case" else ([], [])
            default = default or kind == "case default"
            unread += left
            rows.append({"at": f"{scope.file}:{item.line}", "statement": item.text, "tests": tests,
                         "source_lines": pinned.lines(scope.file, item.line, item.end_line),
                         **({"default": True} if kind == "case default" else {})})
    return rows, unread, default, False


def _covers(test: dict[str, Any], value: int) -> bool:
    """Whether a test names this value; ``pet > 1`` names no single value."""
    if test["relation"] == "range":
        return (test["from"] is None or test["from"] <= value) and (test["to"] is None or value <= test["to"])
    return test["value"] == value


def _documented(pinned: PinnedSource, declared: dict[str, Any]) -> list[dict[str, Any]]:
    file, _, line = declared["at"].rpartition(":")
    name, rows = pinned.file(file), []
    if name is None or not line.isdigit():
        return rows
    for text in (declared.get("description") or "").splitlines():
        match = _OPTION.match(text)
        if not match:
            continue
        # The parser joined these comment lines; find the one this option came from.
        at = next((number for number, raw in enumerate(pinned.lines(name, int(line), int(line) + 60), int(line))
                   if re.sub(r"\s+", " ", text.strip()) in re.sub(r"\s+", " ", raw)), None)
        rows.append({"value": int(match.group(1)), "meaning": match.group(2),
                     "at": f"{name}:{at}" if at else declared["at"],
                     "source_lines": pinned.lines(name, at, at) if at else []})
    return rows


def _target(pinned: PinnedSource, path: str, module: str) -> tuple[Binding, dict]:
    """Select one module declaration independently of local variables and dummy arguments."""
    root, *parts = path.split("%")
    candidates = []
    for row in _declarations(pinned.index, path):
        owner = row.get("via", [row])[0].get("module")
        if owner and (not module or owner.lower() == module):
            binding = pinned.names.module_variable(owner.lower(), root)
            state, why = pinned.names.component(binding, parts)
            if state == "unknown" or binding.kind == UNRESOLVED:
                raise Unverifiable("unresolved_declaration", why or binding.describe(), module=owner)
            if state == "known" and row.get("match") != "unresolved_component":
                candidates.append((binding, row))
    if len(candidates) != 1:
        reason = "ambiguous_declaration" if candidates else "undeclared"
        hint = " Specify the defining module." if candidates else ""
        raise Unverifiable(reason, f"{len(candidates)} module declarations fit {path}.{hint}",
                           candidates=[row for _, row in candidates])
    return candidates[0]


def _pointers(pinned: PinnedSource, path: str, declared_at: str, inputs: list[dict], observed: list[dict]) -> dict:
    index = pinned.index
    columns = []
    # A file can have several readers with different imports. Expand each verified
    # record in its own scope, including fields that precede the switch.
    readers: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for row in inputs:
        readers.setdefault((row["file"], row["procedure"]), set()).add((row["at"], row.get("local_path", path)))
    for (file, procedure), wanted in sorted(readers.items()):
        scope = pinned.scope(procedure)

        def lookup(name: str, scope: Scope = scope) -> ModuleVariable | None:
            binding = pinned.names.resolve(scope, name)
            if binding.kind != MODULE_VARIABLE:
                return None
            return index.module_variables.get((binding.owner, binding.name))

        uses = [use for use in index.io_for_file(file) if use.procedure.lower() == procedure.lower()]
        preamble, records = _procedure_records(index, scope.proc, uses, lookup)
        for record in records:
            if not record.complete:
                continue
            for position, column in enumerate(record.columns, 1):
                if column.repeat:
                    break  # The following positions depend on a run-time count.
                if (record.at, column.path.lower()) in wanted and column.declared_at == declared_at:
                    columns.append({"file": file, "column": column.name, "position": position,
                                    "data_starts_after_line": len(preamble), "record_read_at": record.at})
    return {"dataselector": {"question": "What does this dataset set?", "columns": columns},
            "investigator": {"question": "Which branch ran, with what value?", "variable": path,
                             "source_commit": index.provenance.source_commit,
                             "source_fingerprint": index.provenance.source_fingerprint,
                             "watch": [{"at": row["at"], "procedure": row["procedure"]} for row in observed]}}


@dataclass
class Evidence:
    """Everything found about one switch, before paging. ``switch_audit`` shares it."""

    target: Binding
    declared: dict[str, Any]
    default: dict[str, Any]
    documented: list[dict[str, Any]]
    observed: list[dict[str, Any]]
    #: ``(test, where)`` for each comparison with an integer literal.
    literal: list[tuple[dict[str, Any], str]]
    others: list[dict[str, Any]]
    assigned: list[dict[str, Any]]
    inputs: list[dict[str, Any]]
    gaps: list[dict[str, Any]]


def switch_report(index: SourceIndex, source: PinnedSource | Path | str | None, variable: str = DEFAULT_SWITCH, *,
                  module: str = "", section: str = "", offset: int = 0, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Default, documented options and observed tests of one switch, kept apart."""
    path = field_path(variable)
    if path is None or "%" not in path:
        raise ValueError("variable must be a component path such as bsn_cc%pet")
    module = module.strip().lower()
    if module and not re.fullmatch(r"[a-z_][a-z0-9_]*", module):
        raise ValueError("module must be a Fortran module name")
    head = {"variable": path, **({"module": module} if module else {})}
    tail = {"pin": pin(index), "limits": LIMITS}
    try:
        pinned = PinnedSource.open(index, source)
        if not index.reads_indexed:
            raise Unverifiable("facts_without_reads", "These facts carry no reads; the RHS sidecar is missing.")
        found = collect(pinned, path, module)
        head["module"] = found.target.owner
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, **problem.json(), **tail}

    default, literal, declared_at = found.default, found.literal, found.declared["at"]
    differences: list[dict[str, Any]] = []
    codes = {item["value"]: item for item in found.documented}
    for value, item in codes.items():
        if not any(_covers(test, value) for test, _ in literal):
            differences.append({"difference": "documented_not_tested", "value": value, "at": [item["at"]]})
    for value in sorted({test["value"] for test, _ in literal if "value" in test} - set(codes)):
        differences.append({"difference": "tested_not_documented", "value": value, "at": [
            at for test, at in literal if test.get("value") == value]})
    if default["value"] is not None and found.documented and default["value"] not in codes:
        differences.append({"difference": "default_not_documented", "value": default["value"], "at": [declared_at]})
    for entry in found.observed:
        if entry.get("has_default") is False:
            named = [test for branch in entry["branches"] for test in branch["tests"]]
            unhandled = sorted({value for value in {*codes, *(test["value"] for test, _ in literal if "value" in test)}
                                if not any(_covers(test, value) for test in named)})
            differences.append({"difference": "select_without_default", "at": [entry["at"]],
                                "message": "Any value without a case here selects no branch.",
                                "values_seen_elsewhere_without_a_case": unhandled})
    if not found.documented:
        found.gaps.append({"gap": "documentation", "at": declared_at, "message": "No coded options in the comment."})

    sections = {"documented": found.documented, "observed": found.observed, "differences": differences,
                "other_uses": found.others, "assigned": found.assigned, "inputs": found.inputs, "gaps": found.gaps}
    return {**head, "status": REPORTED, "default": default, **paged(sections, section, offset, limit),
            "pointers": _pointers(pinned, path, declared_at, found.inputs, found.observed), **tail}

def collect(pinned: PinnedSource, path: str, module: str = "") -> Evidence:
    """Gather the evidence for one switch. Raises ``Unverifiable`` when it has no single declaration."""
    index = pinned.index
    target, row = _target(pinned, path, module)
    gaps: list[dict[str, Any]] = [
        {"gap": "configured_value", "message": "The value a dataset sets is not in the source. Ask DataSelector."},
        {"gap": "executed_branch", "message": "No branch here is shown to have run. Ask Investigator."}]
    if index.provenance.writers_missing:
        gaps.append({"gap": "old_facts", "message": f"These facts omit {index.provenance.writers_missing}. Rebuild them "
                     "with swatplus-build."})
    file, _, line = row["at"].rpartition(":")
    name = pinned.file(file)
    default: dict[str, Any] = {"value": _integer(row.get("initializer") or ""), "initializer": row.get("initializer"),
                               "at": row["at"], "declaration": row.get("declaration"),
                               "source_lines": pinned.lines(name, int(line), int(line)) if name else [],
                               "meaning": "Held before any input is read; a file read later may replace it."}
    for owner in row.get("via", ()):
        if owner.get("initializer"):
            default["value"] = None
            gaps.append({"gap": "default", "at": owner["at"], "message": f"{owner['target']} is initialised as a "
                         "whole, which may override the component's default.", "initializer": owner["initializer"]})
    documented = _documented(pinned, row)

    observed: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    literal: list[tuple[dict[str, Any], str]] = []
    root, suffix = path.split("%", 1)
    paths = [f"{local}%{suffix}" for local in pinned.names.import_spellings(root)]
    checked: dict[tuple[str, str], Scope | None] = {}

    def at_site(procedure: str, local_path: str, line: int) -> Scope | None:
        """Keep every kind of evidence on the same declaration, even for whole-record I/O."""
        local = local_path.split("%", 1)[0]
        key = procedure.lower(), local
        if key not in checked:
            checked[key] = None
            try:
                scope = pinned.scope(procedure)
                binding = pinned.names.resolve(scope, local)
                if binding.key == target.key:
                    checked[key] = scope
                elif binding.kind in (UNRESOLVED, UNDECLARED):
                    gaps.append({"gap": "binding", "at": f"{scope.file}:{line}", "name": local,
                                 "message": binding.describe(), "bound_to": binding.json()})
            except Unverifiable as problem:
                gaps.append({"gap": "binding", "at": f"{procedure}:{line}", **problem.json()})
        return checked[key]

    seen: set[tuple[str, int, str]] = set()
    reads = [(read, local_path) for local_path in paths for read in set(index.reads.get(local_path, ()))]
    for read, local_path in sorted(reads, key=lambda pair: (pair[0].procedure.lower(), pair[0].line,
                                                            pair[0].kind, pair[1])):
        scope = at_site(read.procedure, local_path, read.line)
        if scope is None:
            continue
        alias = {"local_path": local_path} if local_path != path else {}
        for item in (item for item in scope.statements if item.line == read.line):
            if read.kind != "condition":
                others.append({**alias, "kind": read.kind, "detail": read.detail, **pinned.evidence(scope, item)})
                continue
            text = _LABEL.sub("", item.text)
            key = (read.procedure.lower(), id(item), local_path)
            if local_path not in re.sub(r"\s+", "", _bare(text)) or key in seen:
                continue
            seen.add(key)
            entry: dict[str, Any] = {**alias, "construct": read.detail, **pinned.evidence(scope, item)}
            unread: list[str] = []
            if read.detail == "select case":
                subject = text[text.index("(") + 1:_closing(text, text.index("("))]
                rows, unread, has_default, closed = _branches(pinned, scope, item)
                if field_path(_unparenthesise(subject)) != local_path:
                    unread.append(subject)
                elif not closed:
                    gaps.append({"gap": "branches", "at": entry["at"], "message": "The end of this select was not "
                                 "found."})
                else:
                    entry.update(branches=rows, has_default=has_default)
                    literal += [(test, branch["at"]) for branch in rows for test in branch["tests"]]
            else:
                loop = _DO_WHILE.match(text)
                condition = (text[loop.end():_closing(text, loop.end() - 1)] if loop else if_condition(text))
                entry["tests"], unread = _tests(condition, local_path) if condition is not None else ([], [text])
                literal += [(test, entry["at"]) for test in entry["tests"]]
            observed.append(entry)
            gaps += [{"gap": "value", "at": entry["at"], "message": "Compared with something other than an integer "
                      "literal, or in a way not read here.", "part": part} for part in unread]
    inputs, assigned = [], []
    for local_path in paths:
        for record in path_prefixes(local_path)[:-1]:
            sites = sorted({read.site for read in index.reads.get(record, ())
                            if read.kind != "index" and at_site(read.procedure, record, read.line)})
            if sites:
                gaps.append({"gap": "whole_record", "message": f"{record} is also used whole, which may carry the "
                             "switch elsewhere.", "sites": sites[:DEFAULT_LIMIT],
                             "omitted": max(0, len(sites) - DEFAULT_LIMIT)})
            for site in index.writers_of(record):
                procedure, _, number = site.rpartition(":")
                if at_site(procedure, record, int(number)):
                    gaps.append({"gap": "whole_record", "at": site, "message": f"{record} is assigned whole here."})

        # Filter by binding before paging. Unrelated READs must not consume the limit.
        details, _ = index.writer_report(local_path, max_reads=sys.maxsize)
        for found in details:
            procedure, _, number = found["at"].rpartition(":")
            scope = at_site(procedure, local_path, int(number))
            if scope is None:
                continue
            alias = {"local_path": local_path} if local_path != path else {}
            via_read = found.get("via") == "read"
            extra = {"file": found["file"], "target": found["target"]} if via_read else {}
            (inputs if via_read else assigned).extend(
                {**alias, **extra, **pinned.evidence(scope, item)}
                for item in scope.statements if item.line == int(number))

    return Evidence(target, row, default, documented, observed, literal, others, assigned, inputs, gaps)
