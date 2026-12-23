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
from pathlib import Path
from typing import Any

from tamandua.index.build import (
    _LOGICAL_RE, SourceIndex, _top_level, _unparenthesise, field_path, if_condition, path_prefixes,
)
from tamandua.index.context import _classify
from tamandua.index.layouts import file_layout, layout_json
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


def _pointers(index: SourceIndex, path: str, files: list[str], observed: list[dict]) -> dict[str, Any]:
    columns = []
    for file in files:
        found = file_layout(index, file)
        layout = layout_json(found) if found else {"records": []}
        columns += [{"file": file, "column": column["name"], "position": column["position"],
                     "data_starts_after_line": layout["data_starts_after"], "record_read_at": record["at"]}
                    for record in layout["records"] for column in record["columns"] if column["path"].lower() == path]
    return {"dataselector": {"question": "What does this dataset set?", "columns": columns},
            "investigator": {"question": "Which branch ran, with what value?", "variable": path,
                             "source_commit": index.provenance.source_commit,
                             "source_fingerprint": index.provenance.source_fingerprint,
                             "watch": [{"at": row["at"], "procedure": row["procedure"]} for row in observed]}}


def switch_report(index: SourceIndex, source: PinnedSource | Path | str | None, variable: str = DEFAULT_SWITCH, *,
                  section: str = "", offset: int = 0, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Default, documented options and observed tests of one switch, kept apart."""
    path = field_path(variable)
    if path is None or "%" not in path:
        raise ValueError("variable must be a component path such as bsn_cc%pet")
    head = {"variable": path}
    tail = {"pin": pin(index), "limits": LIMITS}
    try:
        pinned = PinnedSource.open(index, source)
        if not index.reads_indexed:
            raise Unverifiable("facts_without_reads", "These facts carry no reads; the RHS sidecar is missing.")
        declared = [row for row in _declarations(index, path) if row.get("match") != "unresolved_component"]
        if len(declared) != 1:
            raise Unverifiable("ambiguous_declaration" if declared else "undeclared",
                               f"{len(declared)} declarations fit {path}.", candidates=declared)
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, **problem.json(), **tail}

    row = declared[0]
    gaps: list[dict[str, Any]] = [
        {"gap": "configured_value", "message": "The value a dataset sets is not in the source. Ask DataSelector."},
        {"gap": "executed_branch", "message": "No branch here is shown to have run. Ask Investigator."}]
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
    seen: set[tuple[str, int]] = set()
    for read in sorted(set(index.reads.get(path, ())), key=lambda item: (item.procedure.lower(), item.line, item.kind)):
        try:
            scope = pinned.scope(read.procedure)
        except Unverifiable as problem:
            gaps.append({"gap": "use", "at": read.site, **problem.json()})
            continue
        if pinned.side.scope(read.procedure, path) != "shared":
            gaps.append({"gap": "use", "at": f"{scope.file}:{read.line}", "message": f"{path.split('%')[0]} is a "
                         "local name or argument here, so this may be another variable."})
            continue
        for item in (item for item in scope.statements if item.line == read.line):
            if read.kind != "condition":
                others.append({"kind": read.kind, "detail": read.detail, **pinned.evidence(scope, item)})
                continue
            text = _LABEL.sub("", item.text)
            if path not in re.sub(r"\s+", "", _bare(text)) or (read.procedure.lower(), id(item)) in seen:
                continue
            seen.add((read.procedure.lower(), id(item)))
            entry: dict[str, Any] = {"construct": read.detail, **pinned.evidence(scope, item)}
            unread: list[str] = []
            if read.detail == "select case":
                subject = text[text.index("(") + 1:_closing(text, text.index("("))]
                rows, unread, has_default, closed = _branches(pinned, scope, item)
                if field_path(_unparenthesise(subject)) != path:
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
                entry["tests"], unread = _tests(condition, path) if condition is not None else ([], [text])
                literal += [(test, entry["at"]) for test in entry["tests"]]
            observed.append(entry)
            gaps += [{"gap": "value", "at": entry["at"], "message": "Compared with something other than an integer "
                      "literal, or in a way not read here.", "part": part} for part in unread]
    records = path_prefixes(path)[:-1]
    for record in records:
        sites = sorted({read.site for read in index.reads.get(record, ()) if read.kind != "index"})
        if sites:
            gaps.append({"gap": "whole_record", "message": f"{record} is also used whole, which may carry the switch "
                         "elsewhere.", "sites": sites[:DEFAULT_LIMIT], "omitted": max(0, len(sites) - DEFAULT_LIMIT)})

    details, omitted = index.writer_report(path)
    inputs, assigned = [], []
    for found in details:
        procedure, _, number = found["at"].rpartition(":")
        try:
            scope = pinned.scope(procedure)
            items = [pinned.evidence(scope, item) for item in scope.statements if item.line == int(number)]
        except Unverifiable as problem:
            gaps.append({"gap": "assignment", "at": found["at"], **problem.json()})
            continue
        (inputs if found.get("via") == "read" else assigned).extend(
            {**({"file": found["file"], "target": found["target"]} if found.get("via") else {}), **item}
            for item in items)
    for record in records:
        for site in index.writers_of(record):
            gaps.append({"gap": "whole_record", "at": site, "message": f"{record} is assigned whole here."})
    if omitted:
        gaps.append({"gap": "inputs", "message": "Further READ sites are only counted.", "omitted": omitted})

    differences: list[dict[str, Any]] = []
    codes = {item["value"]: item for item in documented}
    for value, item in codes.items():
        if not any(_covers(test, value) for test, _ in literal):
            differences.append({"difference": "documented_not_tested", "value": value, "at": [item["at"]]})
    for value in sorted({test["value"] for test, _ in literal if "value" in test} - set(codes)):
        differences.append({"difference": "tested_not_documented", "value": value, "at": [
            at for test, at in literal if test.get("value") == value]})
    if default["value"] is not None and documented and default["value"] not in codes:
        differences.append({"difference": "default_not_documented", "value": default["value"], "at": [row["at"]]})
    for entry in observed:
        if entry.get("has_default") is False:
            named = [test for branch in entry["branches"] for test in branch["tests"]]
            unhandled = sorted({value for value in {*codes, *(test["value"] for test, _ in literal if "value" in test)}
                                if not any(_covers(test, value) for test in named)})
            differences.append({"difference": "select_without_default", "at": [entry["at"]],
                                "message": "Any value without a case here selects no branch.",
                                "values_seen_elsewhere_without_a_case": unhandled})
    if not documented:
        gaps.append({"gap": "documentation", "at": row["at"], "message": "No coded options in the comment."})

    sections = {"documented": documented, "observed": observed, "differences": differences, "other_uses": others,
                "assigned": assigned, "inputs": inputs, "gaps": gaps}
    files = sorted({item["file"] for item in inputs})
    return {**head, "status": REPORTED, "default": default, **paged(sections, section, offset, limit),
            "pointers": _pointers(index, path, files, observed), **tail}
