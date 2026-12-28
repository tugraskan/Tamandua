"""Read-only MCP server over the SWAT+ source index.

Serves :mod:`tamandua.index` -- it does no parsing of its own.

Two ways to start it, and the difference is who can run it:

    # builds from source; needs a SWAT+ checkout and swatplus-reference-corpus
    swatplus-mcp --source /path/to/swatplus

    # loads a published facts file and a matching sibling RHS sidecar if present
    swatplus-mcp --facts swatplus-facts.json

The second form makes these tools usable without either build-time checkout.
Build snapshots with ``swatplus-build`` and publish the base and sidecar as
separate release assets.

Tool responses are deliberately terse. The point is to spend fewer tokens than
the assistant would spend finding the answer itself, and a verbose response
gives that back. Tool *descriptions* state that results are exhaustive rather
than sampled -- without that, a model that gets one row back spends further
calls checking whether it was truncated.
"""

from __future__ import annotations

import argparse
from importlib import resources
import json
import os
import sys
from collections import defaultdict
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Callable

from tamandua import __version__
from tamandua.index import (
    IndexError_,
    SourceIndex,
    build_source_index,
    field_path,
    load_snapshot,
    looks_like_swatplus,
    source_fingerprint,
)
from tamandua.index.operator_effects import (
    LIMITS, NOT_INDEXED, call_site, describe_use, effects_json, function_effects, operators_at,
    procedure_operators,
)
from tamandua.index.investigate import (
    ALL_SECTIONS, DEFAULT_LIMIT, MAX_ARGUMENT_CHARS, MAX_LIMIT, MAX_QUESTION_CHARS, TASKS, investigate_source,
)
from tamandua.index.output_columns import output_column
from tamandua.index.trace import TRACE_DEFAULT_LIMIT, TRACE_MAX_LIMIT, TRACE_SECTIONS
from tamandua.index.trace import trace_variable as t_trace_variable
from tamandua.index.build import path_prefixes
from tamandua.output.reader import OutputError, query as query_output

PROTOCOL_VERSION = "2024-11-05"

#: JSON-RPC "invalid params". What a tool call with a wrong argument name or a
#: missing required one gets back, instead of the server exiting.
INVALID_PARAMS = -32602
BUNDLED_FACTS = "data/swatplus-facts.json"
FILE_IO_SUMMARY_PROCEDURES = 3  # per operation
FILE_IO_SUMMARY_LINES = 3       # per procedure and operation
BATCH_MAX_CALLS = 8
BATCH_MAX_ARGUMENT_CHARS = 256
BATCH_MAX_ITEM_BYTES = 8_000  # keeps eight rows plus their JSON envelope below 64 KiB
BATCH_SOURCE_TOOLS = frozenset({
    "breakpoint", "call_path", "callees", "callers", "context_at", "describe_type",
    "file_io", "find_procedure", "loops", "module_variable", "provenance", "record_operators", "scope_at",
    "search_fields", "unit_users", "uses", "writers",
})

def _rows(items: list[Any]) -> list[dict]:
    return [asdict(i) if is_dataclass(i) else i for i in items]


def t_find_procedure(index: SourceIndex, name: str, summary: bool = False) -> Any:
    if not isinstance(summary, bool):
        raise ValueError("summary must be a boolean")
    proc = index.procedure(name)
    if proc is None:
        return {"name": name, "found": "no"}
    answer = {
        "name": proc.name,
        "at": proc.location,
        "kind": proc.kind or "unknown",
        "module": proc.module or "none",
    }
    if summary:
        return {
            **answer, "uses_count": len(proc.uses), "arguments_count": len(proc.arguments),
            "locals_count": len(proc.locals), "select_cases_count": len(proc.select_cases),
            "details": "Set summary=false for the complete procedure details.",
        }
    answer.update(uses=_rows(proc.uses) or "none", arguments=_rows(proc.arguments) or "none",
                  locals=_rows(proc.locals) or "none")
    if proc.select_cases:
        answer["select_cases"] = _rows(proc.select_cases)
    return answer


def t_callers(index: SourceIndex, procedure: str) -> Any:
    # Echo the question. A bare list renders as an unlabelled word -- one real
    # session read `command` as an empty response and fell back to grep.
    callers = index.callers_of(procedure)
    answer: dict[str, Any] = {"procedure": procedure, "callers": callers or "none"}
    sites = index.call_sites_of(procedure)
    if sites:
        answer["call_sites"] = sites
    elif callers:
        # Facts older than format 6 name callers without their lines.
        answer["call_sites"] = "not recorded in these facts; rebuild to get them"
    # A function bound to an operator is called by `a / b`, which no CALL or
    # name shows. Kept apart from `callers`, which stays ordinary calls.
    if index.operators is None:
        proc = index.procedure(procedure)
        if proc is not None and proc.kind not in ("subroutine", "program"):
            answer["operator_calls"] = NOT_INDEXED
        return answer
    used = index.operators.uses_of(procedure)
    if used:
        answer["operator_callers"] = sorted({use.procedure for use in used})
        answer["operator_call_sites"] = [call_site(index, use) for use in used]
    elif index.operators.interfaces_of(procedure):
        answer["operator_callers"] = "none"
    possible = index.operators.possible_uses_of(procedure)
    if possible:
        answer["operator_unresolved"] = [f"{call_site(index, use)}: {use.reason}" for use in possible]
    return answer


def t_callees(index: SourceIndex, procedure: str) -> Any:
    answer: dict[str, Any] = {"procedure": procedure, "callees": index.callees_of(procedure) or "none"}
    if index.operators is None:
        answer["operator_calls"] = NOT_INDEXED
        return answer
    used = index.operators.uses_in(procedure)
    called = sorted({use.function for use in used if use.function})
    if called:
        answer["operator_callees"] = called
    unresolved = [f"line {use.line}: {describe_use(index, use)}" for use in used if not use.resolved]
    if unresolved:
        answer["operator_unresolved"] = unresolved
    return answer


def t_record_operators(index: SourceIndex, procedure: str) -> Any:
    """What ``a / b`` on whole records runs, from either end.

    For a function bound to an operator: what it does to every field, what it
    leaves out, and each call. For any other procedure: the operators it applies.
    """
    proc = index.procedure(procedure)
    if proc is None:
        return {"procedure": procedure, "found": "no"}
    if index.operators is None:
        return {"procedure": proc.name, "operators": NOT_INDEXED}
    effects = function_effects(index, proc.name)
    answer: dict[str, Any] = {"procedure": proc.name}
    if effects is not None:
        answer.update(effects_json(index, effects))
    rows = procedure_operators(index, proc.name)
    if rows or effects is None:
        answer["applies"] = rows or "none"
    gaps = [f"{proc.path}:{item.line}: {item.reason}" for item in index.operators.gaps
            if item.procedure.lower() == proc.name.lower()]
    if gaps:
        answer["not_examined"] = gaps
    if effects is not None or any("findings" in row for row in rows):
        answer["limits"] = list(LIMITS)
    return answer


def _io_rows(uses: list[Any]) -> list[dict]:
    rows = _rows(uses)
    # Keep the original compact table when no record has a guarded retry.
    if not any(row.get("buffered") for row in rows):
        for row in rows:
            row.pop("buffered", None)
    return rows


def t_file_io(index: SourceIndex, file: str, summary: bool = False) -> Any:
    if not isinstance(summary, bool):
        raise ValueError("summary must be a boolean")
    uses = index.io_for_file(file)
    if not summary:
        return _io_rows(uses)

    grouped: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for use in uses:
        grouped[use.op][use.procedure].append(use.line)
    operations = []
    locations = []
    for op, procedures in sorted(grouped.items()):
        shown_sites = 0
        for procedure in sorted(procedures, key=str.casefold)[:FILE_IO_SUMMARY_PROCEDURES]:
            lines = procedures[procedure]
            shown = sorted(lines)[:FILE_IO_SUMMARY_LINES]
            locations.append({"op": op, "procedure": procedure, "lines": shown,
                              "omitted_sites": len(lines) - len(shown)})
            shown_sites += len(shown)
        total = sum(map(len, procedures.values()))
        operations.append({"op": op, "total_sites": total, "total_procedures": len(procedures),
                           "omitted_sites": total - shown_sites,
                           "omitted_procedures": max(0, len(procedures) - FILE_IO_SUMMARY_PROCEDURES)})
    return {
        "file": file, "total_sites": len(uses),
        "omitted_sites": sum(item["omitted_sites"] for item in operations),
        "operations": operations, "locations": locations,
        "details": "Set summary=false for every I/O site, unit and field.",
    }


def t_unit_users(index: SourceIndex, unit: str, op: str = "") -> Any:
    return _io_rows(index.io_for_unit(unit, op))


def t_writers(index: SourceIndex, variable: str) -> Any:
    details, omitted = index.writer_report(variable)
    path = field_path(variable) or variable.strip().lower()
    whole = []
    for row in details:
        if row.get("via") != "read":
            procedure, _, line = row["at"].rpartition(":")
            found = operators_at(index, procedure, int(line), row.get("target", path)) if line.isdigit() else []
            if found:
                row["operators"] = found
    # `hrc_a = hrc_a / n` sets `hrc_a%emit_c` too, through a function.
    for record in path_prefixes(path)[:-1]:
        for site in index.writers_of(record):
            procedure, _, line = site.rpartition(":")
            found = operators_at(index, procedure, int(line), record) if line.isdigit() else []
            if found:
                whole.append({"at": site, "record": record, "operators": found})
    return {
        "variable": variable,
        "assignments": details or "none",
        **({"coverage_note": f"These facts omit {index.provenance.writers_missing}. Rebuild with swatplus-build."}
           if index.provenance.writers_missing else {}),
        **({"record_operators": whole} if whole else {}),
        **({"record_operators": NOT_INDEXED} if index.operators is None and "%" in path else {}),
        **({"reads_omitted": {"count": sum(omitted.values()), "by_file": dict(sorted(omitted.items()))}}
           if omitted else {}),
    }


def t_uses(index: SourceIndex, variable: str, kind: str = "") -> Any:
    """Where a variable's value is read -- the reverse of ``writers``.

    Answers what documentation review asks of an input: is it read at all, in
    which formula, as a fraction or a percent, or only copied somewhere else.
    A ``copy`` row moves the value whole (``a%x = b%x``) and its ``detail`` is
    where it went; when every row is a copy the value is never computed with
    under that name, and the ``detail`` paths are where to look next.
    """
    if not index.reads_indexed:
        # Facts without a read index must not answer "read nowhere".
        return {"variable": variable, "reads": (
            "not indexed -- these facts carry no reads; they are in the "
            "format-2 swatplus-rhs.json beside the facts file, which "
            "swatplus-build writes")}
    wanted = {item.strip().lower() for item in kind.split(",") if item.strip()}
    rows = [
        {"path": row["path"], "at": row["at"], "in": row["procedure"],
         "kind": row["kind"], "detail": row["detail"] or "none",
         "statement": row["statement"]}
        for row in index.read_details(variable)
        if not wanted or row["kind"] in wanted
    ]
    if not rows:
        return {"variable": variable, "reads": "none",
                **({"kind": kind} if wanted else {})}
    return rows


def t_loops(index: SourceIndex, procedure: str) -> Any:
    return _rows(index.loops_in(procedure))


def t_provenance(index: SourceIndex) -> Any:
    return {
        **asdict(index.provenance),
        "scanner_warning_count": len(index.scanner_warnings),
    }


def _warning_rows(index: SourceIndex, procedures: set[str]) -> list[dict]:
    """Warnings relevant to the procedures named by one tool answer."""

    seen: set[tuple[str, int, str]] = set()
    rows: list[dict] = []
    for procedure in sorted(procedures):
        for warning in index.warnings_for_procedure(procedure):
            key = (warning.file, warning.line, warning.code)
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "code": warning.code,
                "at": f"{warning.file}:{warning.line}",
                "procedure": warning.procedure or "file-level",
                "message": warning.message,
            })
    return rows


def _procedures_in_payload(name: str, args: dict, payload: Any) -> set[str]:
    """Find procedure names already present in a tool's question or answer."""

    procedures: set[str] = set()
    if isinstance(args.get("procedure"), str):
        procedures.add(args["procedure"])
    if name == "find_procedure" and isinstance(args.get("name"), str):
        procedures.add(args["name"])

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"procedure", "in"} and isinstance(item, str):
                    procedures.add(item)
                elif key == "assigned_at" and isinstance(item, list):
                    for site in item:
                        if isinstance(site, str) and ":" in site:
                            procedures.add(site.rsplit(":", 1)[0])
                elif key == "at" and isinstance(item, str) and ":" in item:
                    procedures.add(item.rsplit(":", 1)[0])
                else:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(payload)
    return procedures


def _tool_warnings(index: SourceIndex, name: str, args: dict, payload: Any) -> list[dict]:
    procedures = _procedures_in_payload(name, args, payload)
    if name == "file_io" and args.get("summary") is True:
        procedures.update(item.procedure for item in index.io_for_file(args["file"]))
    return _warning_rows(index, procedures)


def t_search_fields(index: SourceIndex, text: str) -> Any:
    """Ordinary words to an identifier, from what the source says a field means."""
    hits = index.search_fields(text)
    if not hits:
        return {"query": text, "matches": "none"}
    return [
        {"field": f.path, "type": f.vartype or "none", "units": f.units or "none",
         "means": f.description or "none", "at": f.location}
        for f in hits
    ]


def t_describe_type(index: SourceIndex, name: str) -> Any:
    """Every field of a derived type -- what `aqu_d(iaq)` actually contains."""
    derived = index.derived_type(name)
    if derived is None:
        return {"type": name, "found": "no"}
    return [
        {"field": f.name, "type": f.vartype or "none", "units": f.units or "none",
         "means": f.description or "none", "declaration": f.declaration or "none"}
        for f in derived.fields
    ]


def t_module_variable(index: SourceIndex, name: str, module: str = "") -> Any:
    """A variable declared in a module body: where it lives, and whether the
    bare name is ambiguous.

    Answers the question an index of types and locals cannot: `aqu_d` is a
    module-level instance of `aquifer_dynamic`, and `describe_type` can list
    that type's components without anything being able to confirm that the
    instance exists or which module owns it.

    Candidates are returned as a set, never narrowed to one. Intel mangles a
    module variable as ``<module>_mp_<name>``, so a symbol map keyed on the
    bare name has to choose a module -- and 15 SWAT+ names are declared in
    more than one. `hsaltb_d` is in both `output_ls_salt_module` and
    `salt_module`; a caller that knows its frame's ``use`` statements can pick
    correctly, and one that does not needs to see the ambiguity rather than a
    confident wrong answer.
    """

    def row(item: Any) -> dict:
        answer = {
            "variable": item.name,
            "module": item.module,
            "type": item.vartype or "none",
            "declared_at": f"{item.module}:{item.line}",
            "declaration": item.declaration or "none",
            "units": item.units or "none",
            "means": item.description or "none",
        }
        if item.initial is not None:
            answer["initial"] = item.initial
        if item.is_parameter:
            # No runtime storage, so no object symbol to evaluate against.
            answer["parameter"] = "yes -- compile-time constant, no object symbol"
        return answer

    if module:
        found = index.module_variable(module, name)
        if found is None:
            return {"variable": name, "module": module, "found": "no"}
        return row(found)

    candidates = index.module_variables_named(name)
    if candidates:
        if len(candidates) == 1:
            return row(candidates[0])
        return {
            "variable": name,
            "declared_in": [c.module for c in candidates],
            "ambiguous": "the bare name is not unique; pass module= to choose",
            "candidates": [row(c) for c in candidates],
        }

    matches = index.search_module_variables(name)
    if not matches:
        return {"variable": name, "found": "no"}
    return {"variable": name, "exact": "none",
            "similar": [row(m) for m in matches]}


def t_call_path(index: SourceIndex, procedure: str) -> Any:
    """How execution reaches a routine, from an entry point down."""
    paths = index.paths_to(procedure)
    if not paths:
        return {"procedure": procedure, "paths": "none resolved"}
    return [{"path": " -> ".join(p)} for p in paths]


def t_breakpoint(index: SourceIndex, variable: str) -> Any:
    """Where to stop to watch a variable, and on what condition.

    The chain a debugging question needs: who assigns it, what loops enclose
    that line, and -- when the routine has no loop of its own -- which caller
    supplies the index. A loop listing alone cannot answer the last case, which
    is the common one for per-object routines.
    """
    result = index.breakpoint_for(variable)
    if not result.get("stops"):
        return {"variable": variable, "assigned": "nowhere found"}
    rows = []
    for stop in result["stops"]:
        row = {"break_at": stop["at"], "in": stop["procedure"]}
        if stop.get("scope") == "unresolved":
            row["scope"] = "loop nesting unresolved when the index was built"
        elif stop.get("loops"):
            row["indexes"] = ",".join(
                loop["index"] or "while" for loop in stop["loops"])
            row["condition"] = stop.get("condition", "")
        else:
            row["indexes"] = "none here"
            row["index_from"] = ",".join(stop.get("callers", [])) or "unknown"
        rows.append(row)
    return rows


def t_scope_at(index: SourceIndex, procedure: str, line: str) -> Any:
    """Which loops enclose a given line of a procedure."""
    proc = index.procedure(procedure)
    if proc is None:
        return {"procedure": procedure, "found": "no"}
    if not str(line).strip().isdigit():
        return {"procedure": procedure, "error": f"line must be a number, got {line!r}"}
    scopes = index.scope_at(proc.path, int(line))
    if scopes is None:
        return {"procedure": procedure,
                "scope": "loop nesting unresolved when the index was built"}
    if not scopes:
        return {"procedure": procedure, "line": line, "loops": "none",
                "index_from": ",".join(index.callers_of(procedure)) or "unknown"}
    return [{"index": s.index or "while", "lines": f"{s.start}-{s.end}",
             "header": s.header} for s in scopes]


def t_context_at(index: SourceIndex, procedure: str, line: int | str) -> Any:
    """Lexical IF/CASE branches and DO loops enclosing a source line."""
    proc = index.procedure(procedure)
    if proc is None:
        return {"procedure": procedure, "status": "procedure_not_found"}
    try:
        number = int(str(line).strip())
    except ValueError:
        number = 0
    if number < 1:
        return {"procedure": proc.name, "error": f"line must be a positive integer, got {line!r}"}
    status, regions, notes = index.context_at(proc.name, number)
    answer = {"procedure": proc.name, "file": proc.path, "line": number, "status": status,
              "context": [asdict(item) for item in regions]}
    if notes:
        answer["notes"] = [asdict(item) for item in notes]
    if status == "not_indexed":
        answer["detail"] = "These facts carry no control context for this procedure. Rebuild with swatplus-build."
    elif status == "outside_procedure":
        answer["procedure_location"] = proc.location
    return answer


def t_read_output(index: SourceIndex, file: str, column: str,
                  where: str = "", label_by: str = "") -> Any:
    """Summarise a column of a run's output.

    The one question no index can answer: a run's numbers exist only on the
    machine that produced them. Returns the shape of the series rather than the
    series -- and declines on files whose header does not line up with their
    data, where indexing a column by position answers confidently and wrongly.
    """
    path = Path(file)
    if not path.is_absolute():
        path = Path(index.provenance.source_path).parent / file
    filters: dict[str, str] = {}
    for clause in filter(None, (c.strip() for c in where.split(","))):
        key, _, value = clause.partition("=")
        if value:
            filters[key.strip()] = value.strip()
    try:
        summary = query_output(path, column, where=filters or None,
                               label_by=label_by or None)
    except OutputError as exc:
        return {"file": file, "error": str(exc)}
    return {"result": summary.render()}


def t_output_column(index: SourceIndex, file: str, column: str = "", position: int | None = None,
                    check: str = "") -> Any:
    """What fills a printed column, from the source, and whether a real file agrees."""
    path = Path(check) if check else None
    if path is not None and not path.is_absolute():
        path = Path(index.provenance.source_path).parent / path
    return output_column(index, file, column, position, path)


def _batch_item(index: SourceIndex, position: int, call: Any) -> dict:
    item: dict[str, Any] = {"index": position}

    def error(code: str, message: str, **details: Any) -> dict:
        return {**item, "error": {"code": code, "message": message, **details}}

    if not isinstance(call, dict) or len(call) > 2 or call.keys() - {"name", "arguments"}:
        return error("invalid_call", "Each call must be an object with a name and optional arguments.")
    name = call.get("name")
    if not isinstance(name, str) or not name or len(name) > 64:
        return error("invalid_call", "Each call must name a source tool using at most 64 characters.")
    item["name"] = name
    if name not in BATCH_SOURCE_TOOLS:
        return error("tool_not_allowed", "Only indexed source lookups are allowed in batch.")
    args = call.get("arguments", {})
    accepted = accepted_arguments(name)
    if not isinstance(args, dict) or len(args) > len(accepted) or args.keys() - set(accepted):
        return error("invalid_arguments", f"Expected an arguments object for {name} with keys from {accepted}.")
    for value in args.values():
        if isinstance(value, str) and len(value) <= BATCH_MAX_ARGUMENT_CHARS:
            continue
        if isinstance(value, int) and value.bit_length() <= 63:  # includes booleans
            continue
        return error("invalid_arguments", f"Use booleans, small integers, or strings of at most "
                                          f"{BATCH_MAX_ARGUMENT_CHARS} characters.")
    try:
        payload = dispatch(index, name, args)
        warnings = _tool_warnings(index, name, args, payload)
    except Exception as exc:  # one failed lookup must leave the rest of the batch usable
        return error("lookup_failed", f"{type(exc).__name__}: {str(exc)[:300]}")
    result = {**item, "result": payload}
    if warnings:
        result["scanner_warnings"] = warnings

    # JSON is ASCII escaped, so the encoded character count is the byte count.
    # Stop as soon as the item cannot fit, without constructing a large string.
    remaining = BATCH_MAX_ITEM_BYTES
    for part in json.JSONEncoder(separators=(",", ":")).iterencode(result):
        remaining -= len(part)
        if remaining < 0:
            hint = "Run this lookup separately."
            if name in {"find_procedure", "file_io"} and not args.get("summary"):
                hint = "Run this lookup separately or retry with summary=true."
            return error("response_too_large", hint, max_bytes=BATCH_MAX_ITEM_BYTES)
    return result


def t_batch(index: SourceIndex, calls: list) -> dict:
    if not isinstance(calls, list) or not 1 <= len(calls) <= BATCH_MAX_CALLS:
        raise ValueError(f"calls must be an array of 1–{BATCH_MAX_CALLS} source lookups")
    return {"results": [_batch_item(index, position, call) for position, call in enumerate(calls)]}


def _one(prop: str, desc: str, *, summary: bool = False) -> dict:
    properties = {prop: {"type": "string", "description": desc}}
    if summary:
        properties["summary"] = {"type": "boolean", "default": False,
                                 "description": "Return a concise summary. Full details are the default."}
    return {
        "type": "object",
        "properties": properties,
        "required": [prop],
    }


TOOLS: list[tuple[str, str, dict, Callable]] = [
    ("find_procedure", "Locate a SWAT+ procedure -- subroutine, function, or the "
                       "main program (main) -- source file, line range, module, "
                       "module imports and only lists, every argument and local "
                       "declaration with source line/type/initial/inline units and "
                       "meaning, and select-case vocabularies. Returns all stored "
                       "fields by default. Set summary=true for location, kind, "
                       "module and section counts. "
                       "Returns advisory scanner warnings in a second content "
                       "block when this procedure has any; these are not compiler errors.",
     _one("name", "Procedure name, e.g. aqu_read", summary=True), t_find_procedure),
    ("callers", "Routines that call this procedure, and every call site as "
                "file:line (caller) -- the main program (main.f90.in) "
                "included. Exhaustive over the whole tree, never sampled or "
                "truncated -- one result means exactly one caller, not a "
                "partial list. A function bound to an operator also lists "
                "`operator_callers` and `operator_call_sites`, the whole-record "
                "`a + b` statements that run it, and `operator_unresolved` where "
                "it is only possible.",
     _one("procedure", "Procedure name"), t_callers),
    ("callees", "Routines this procedure calls. Exhaustive, not truncated. "
                "`operator_callees` are functions its whole-record operators run.",
     _one("procedure", "Procedure name"), t_callees),
    ("record_operators", "Arithmetic hidden in whole-record operators: `a = a / b` on "
                         "derived types runs a function bound by `interface operator`. "
                         "Give that function (carbon_residue_gl_div) for what it does to "
                         "every field with source lines, fields it never assigns, "
                         "assigns twice or combines another way, and every call. Give "
                         "any other procedure for the operators it applies, resolved "
                         "from declared operand types or marked unresolved with why. "
                         "Findings are places to read (needs_review, explained, "
                         "unknown), not confirmed model errors. JSON in all modes.",
     _one("procedure", "Operator function or calling procedure"), t_record_operators),
    ("file_io", "Which routines open/read/write a file, with unit numbers and "
                "lines. Resolves output files opened via open_output_file. "
                "Returns every site by default. Set summary=true for operation "
                "totals and up to three procedures per operation and three lines "
                "per procedure, with omissions counted.",
     _one("file", "File name, e.g. aquifer.aqu or aquifer_day.txt", summary=True), t_file_io),
    ("unit_users", "Routines using a Fortran unit number, and the file each use "
                   "targets. Optionally filter by operation. Exhaustive, not "
                   "truncated.",
     {"type": "object",
      "properties": {"unit": {"type": "string", "description": "Unit number, e.g. 107"},
                     "op": {"type": "string", "description": "Optional: open, read, or write"}},
      "required": ["unit"]}, t_unit_users),
    ("writers", "Routines that set a variable, with line numbers and the "
                "complete logical assignment statement -- plain variables, "
                "arrays and derived-type paths alike -- when the RHS sidecar "
                "is installed. Assignments to its components follow, each "
                "naming its `target` path, then the READ statements that load "
                "it or a component (`via: read`, with the `file` read; an "
                "implied DO loads its items), then those that load a whole "
                "record it is part of, which also name that `record`. "
                "Facts built with index format 7 include logical IF assignments, and format 12 "
                "those with brackets inside a subscript; `coverage_note` says when some are missing. "
                "All indexed assignments are listed. At most 20 READ sites are listed, and "
                "`reads_omitted` counts the rest by file. Relevant "
                "scanner warnings are returned separately when present. "
                "`operators` on a row names the function a whole-record operator "
                "runs, or why it is unresolved; plain arithmetic has none. For a "
                "component, `record_operators` lists operators that set its whole "
                "record. For where a value is read rather than set, use `uses`.",
     _one("variable", "Variable or derived-type root, e.g. sw_volume_begin"), t_writers),
    ("uses", "Where a variable's value is READ -- the reverse of writers (not "
             "module `use` imports). Give a component name (bmp_sed, matching "
             "it under any parent) or a full path (hru%lumv%bmp_sed, which "
             "also matches the fields beneath it). Each row: the path read, "
             "file:line, routine, kind, detail and the statement. Kinds: "
             "assignment (computed with; detail = variable assigned), copy "
             "(the whole right-hand side, value only moved; detail = where "
             "it went), condition (detail = if/else if/do while/select "
             "case/case/where), loop_bounds, call_argument and "
             "function_argument (detail = routine), output (detail = file), "
             "io_control, index (a subscript), allocate. Declarations, the "
             "read statement that fills the value, and comments are not "
             "reads. No rows means the value is never read under that name. "
             "Exhaustive, never sampled or truncated.",
     {"type": "object",
      "properties": {
          "variable": {"type": "string",
                       "description": "Component or variable name, e.g. bmp_sed, "
                                      "or a full path, e.g. hru%lumv%bmp_sed"},
          "kind": {"type": "string",
                   "description": "Optional: only these kinds, comma-separated, "
                                  "e.g. assignment,condition"},
      },
      "required": ["variable"]}, t_uses),
    ("loops", "Loop headers in a procedure with their index variables and start/end lines, "
              "for setting a conditional breakpoint. Exhaustive -- every loop in "
              "the procedure, not a sample. Relevant scanner warnings are "
              "returned separately when present.",
     _one("procedure", "Procedure name"), t_loops),
    ("provenance", "Which SWAT+ checkout and commit this index describes, its "
                   "compile-check status, and scanner-warning count.",
     {"type": "object", "properties": {}}, t_provenance),
    ("search_fields", "Find a variable from ordinary words. Searches what the "
                      "source says each field means, e.g. 'recharge' or "
                      "'lateral flow', and returns identifiers with units.",
     _one("text", "Words to look for, e.g. lateral flow"), t_search_fields),
    ("describe_type", "Every field of a derived type, with units, meaning and "
                      "declaration -- what a state object like aqu_d actually "
                      "contains, including whether a component is a scalar "
                      "or a dimension(:), allocatable array.",
     _one("name", "Type name, e.g. aquifer_dynamic"), t_describe_type),
    ("module_variable", "A variable declared in a module body -- its declaring "
                        "module, type, full declaration (so an allocatable "
                        "array is distinguishable from a scalar), line, "
                        "units and meaning. This is the program's global "
                        "state: a state object like aqu_d is a module-level "
                        "instance, which describe_type cannot confirm exists. "
                        "Where a bare name is declared in more than one "
                        "module, every candidate is returned rather than one "
                        "being chosen. Falls back to a name and "
                        "documented-meaning search when there is no exact "
                        "match. Exhaustive, not truncated.",
     {"type": "object",
      "properties": {
          "name": {"type": "string", "description": "Variable name, e.g. aqu_d"},
          "module": {"type": "string",
                     "description": "Optional declaring module, to disambiguate"},
      },
      "required": ["name"]}, t_module_variable),
    ("call_path", "How execution reaches a procedure, from an entry point down. "
                  "Paths from the main program come first; a path from a "
                  "routine nothing calls follows only where slots remain.",
     _one("procedure", "Procedure name, e.g. aqu_1d_control"), t_call_path),
    ("read_output", "Summarise a column of a run's output file: count, first, "
                    "last, min and max with where they occurred, and how many "
                    "values went negative.",
     {"type": "object",
      "properties": {
          "file": {"type": "string", "description": "Output file, e.g. hru_wb_aa.txt"},
          "column": {"type": "string", "description": "Column name, e.g. surq_gen"},
          "where": {"type": "string", "description": "Optional filter, e.g. name=hru0001"},
          "label_by": {"type": "string", "description": "Column naming where min/max occurred"},
      },
      "required": ["file", "column"]}, t_read_output),
    ("output_column", "Which Fortran WRITE item fills a printed output column: denit in "
                      "hru_nb_day.txt is hnb_d%denit, with the header, units row, WRITE, "
                      "FORMAT and declaration lines. `printed_unit` is what the file says; "
                      "`declared_unit` is the source comment. Status is resolved, ambiguous "
                      "(repeated label, or writes that differ; pass position), "
                      "label_conflict (the label names another item than the one printed), "
                      "unresolved with the reason, or not_found. Omit column and position to list every "
                      "column. `check` compares the top of an actual file and reports it "
                      "under `measured`, apart from the static evidence; `first_value` is "
                      "given only if the units row and whole data row fit the source, else "
                      "`row` says why. For a column's values "
                      "use read_output. JSON in all modes.",
     {"type": "object", "properties": {
         "file": {"type": "string", "description": "Output file name, e.g. hru_nb_day.txt"},
         "column": {"type": "string", "description": "Label as printed, e.g. denit"},
         "position": {"type": "integer", "minimum": 1,
                      "description": "Header column counted from 1, to choose among repeated labels"},
         "check": {"type": "string", "description": "Optional path of an actual output file to compare"},
     }, "required": ["file"]}, t_output_column),
    ("breakpoint", "Where to stop to watch a variable, and on what condition: "
                   "the routines that assign it, the loops enclosing each "
                   "assignment, and their index variables. Relevant scanner "
                   "warnings are returned separately when present.",
     _one("variable", "Variable or field path, e.g. aqu_d%rchrg"), t_breakpoint),
    ("scope_at", "Which loops enclose a given line of a procedure, outermost "
                 "first -- the variables live at that point. Relevant scanner "
                 "warnings are returned separately when present.",
     {"type": "object",
      "properties": {"procedure": {"type": "string", "description": "Procedure name"},
                     "line": {"type": "string", "description": "Line number"}},
      "required": ["procedure", "line"]}, t_scope_at),
    ("context_at", "Static source context for a line of a procedure: enclosing "
                   "IF branches, logical IF actions, SELECT CASE branches and DO "
                   "loops, outermost first. Includes header line numbers and prior "
                   "tests for ELSE IF and ELSE. Status reports old facts and "
                   "unresolved or ambiguous source. No runtime evaluation.",
     {"type": "object", "properties": {
         "procedure": {"type": "string", "description": "Procedure name"},
         "line": {"type": "integer", "minimum": 1, "description": "Physical source line number"},
     }, "required": ["procedure", "line"]}, t_context_at),
    ("trace_variable", "Static evidence for one exact variable path: declarations and "
                       "initializers, inputs, assignments, uses and outputs, with "
                       "source locations and lexical context. Possible ancestor-record "
                       "effects and one-hop copy inputs are marked separately from "
                       "direct evidence. Section counts report omissions and pagination.",
     {"type": "object", "properties": {
         "variable": {"type": "string", "description": "Exact path, e.g. hnb_d%denit"},
         "section": {"type": "string", "enum": list(TRACE_SECTIONS),
                     "description": "Optional section to return. Default returns all sections."},
         "offset": {"type": "integer", "minimum": 0, "default": 0,
                    "description": "Next offset from a section's counts. Requires section when nonzero."},
         "limit": {"type": "integer", "minimum": 1, "maximum": TRACE_MAX_LIMIT,
                   "default": TRACE_DEFAULT_LIMIT, "description": "Maximum rows per returned section."},
     }, "required": ["variable"]}, t_trace_variable),
    ("batch", "Run up to eight independent indexed source lookups in request order. "
              "Each result has its own error or payload and any scanner advisories. "
              "Oversized items return an explicit error. The response is structured "
              "JSON in all modes. Batch, output_column, read_output and trace_variable are unavailable "
              "inside batch; call them directly.",
     {"type": "object", "properties": {"calls": {
         "type": "array", "minItems": 1, "maxItems": BATCH_MAX_CALLS,
         "items": {"type": "object", "properties": {
             "name": {"type": "string", "enum": sorted(BATCH_SOURCE_TOOLS)},
             "arguments": {"type": "object", "description": "Arguments for this source tool"},
         }, "required": ["name"], "additionalProperties": False},
     }}, "required": ["calls"], "additionalProperties": False}, t_batch),
]


#: Listed, callable and mentioned only when the server is started with
#: ``--investigate``. Without the flag nothing a client sees changes.
INVESTIGATE_TOOL: tuple[str, str, dict, Callable] = (
    "investigate_source",
    "Start here for a question about SWAT+ source. Routes a question, or one exact target, to "
    "indexed lookups and returns a short reply: file:line sites grouped by routine and the "
    "conditions around them, with total and shown counts. Covers variables, procedures and their "
    "calls, and file I/O. For omitted rows, run a call from `next`, or pass the result's target, task "
    "and within with a section and its next_offset. An ambiguous name returns candidates to pass "
    "as target and task. `text_in` means the statement is quoted at the same line in that section. "
    "In `under`, a bare @line repeats the condition quoted earlier for that routine. "
    "Sites without text have none stored. Static evidence only. JSON in all modes.",
    {"type": "object", "properties": {
        "question": {"type": "string", "maxLength": MAX_QUESTION_CHARS,
                     "description": "Question naming the variable, procedure or file, e.g. Where is "
                                    "aqu_d%rchrg set? Give this or target."},
        "target": {"type": "string", "maxLength": MAX_ARGUMENT_CHARS,
                   "description": "Exact name instead of a question, e.g. aqu_d%rchrg, aqu_1d_control or aquifer.aqu"},
        "task": {"type": "string", "enum": list(TASKS), "description": "What target is"},
        "within": {"type": "string", "maxLength": MAX_ARGUMENT_CHARS,
                   "description": "Only sites in this procedure. For a procedure target, the caller. For a "
                                  "variable, also the declaring module."},
        "section": {"type": "string", "enum": list(ALL_SECTIONS),
                    "description": "Return only this section. Needs target and task."},
        "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "next_offset of that section"},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT,
                  "description": "Maximum sites per section"},
    }, "additionalProperties": False},
    investigate_source,
)


def _tools(investigate: bool) -> list[tuple[str, str, dict, Callable]]:
    return [INVESTIGATE_TOOL, *TOOLS] if investigate else TOOLS


def tool_specs(investigate: bool = False) -> list[dict]:
    return [{"name": n, "description": d, "inputSchema": s} for n, d, s, _ in _tools(investigate)]


def dispatch(index: SourceIndex, name: str, args: dict, investigate: bool = False) -> Any:
    for tool_name, _, _, fn in _tools(investigate):
        if tool_name == name:
            return fn(index, **args)
    raise ValueError(f"unknown tool: {name}")


def accepted_arguments(name: str, investigate: bool = False) -> list[str]:
    """The argument names a tool takes, for a bad-call message worth reading."""
    for tool_name, _, schema, _ in _tools(investigate):
        if tool_name == name:
            return sorted((schema.get("properties") or {}).keys())
    return []


def _cell(key: str, value: Any) -> str:
    """One field of a compact row.

    Nested sequences are joined rather than repr'd -- `str(("a", "b"))` emits a
    Python tuple, quotes and all, which is noise the caller pays for. The unit
    number carries its name because unit and line are otherwise two bare numbers
    in adjacent columns; that exact ambiguity cost eight tool calls when the
    rendered index had it.
    """
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value) if value else "none"
    if key == "unit" and value not in (None, "", "-"):
        return f"unit={value}"
    # An empty cell reads as a broken response rather than an absent value.
    return "none" if value is None or value == "" else str(value)


def render_compact(payload: Any) -> str:
    """Pipe-delimited rows instead of JSON.

    For the tabular results these tools return, a JSON envelope repeats every
    key on every row -- real cost, given the whole point is to spend fewer
    tokens than searching would.
    """
    if isinstance(payload, list):
        if payload and isinstance(payload[0], dict):
            # Union of keys in first-seen order. Taking them from the first row
            # silently drops any column later rows add -- `breakpoint` returns a
            # condition only for the stops that sit inside a loop, and those
            # conditions vanished entirely.
            keys: list[str] = []
            for row in payload:
                for key in row:
                    if key not in keys:
                        keys.append(key)
            return "\n".join(
                ["|".join(keys)]
                + ["|".join(_cell(k, row.get(k)) for k in keys) for row in payload]
            )
        return "\n".join(str(x) for x in payload)
    if isinstance(payload, dict):
        return "|".join(f"{k}={_cell(k, v)}" for k, v in payload.items())
    return str(payload)


def _render_file_io_summary(payload: dict) -> str:
    header = {key: value for key, value in payload.items() if key not in {"operations", "locations"}}
    return "\n".join(render_compact(part) for part in
                     (header, payload["operations"], payload["locations"]) if part)


def handle(index: SourceIndex, request: dict, compact: bool,
           source_note: str | None = None, investigate: bool = False) -> dict | None:
    """Turn one JSON-RPC request into a response, or None for a notification."""
    method, rid = request.get("method"), request.get("id")

    if method == "initialize":
        instructions = (
            "Use these facts-only tools before shell or web search for "
            "questions about SWAT+ Fortran source. For a named input or "
            "output file, call file_io first. Scanner warnings are advisory "
            "structure checks, not proof that the source compiles; call "
            "provenance for compile-check status."
        )
        if investigate:
            instructions = (
                "Start questions about SWAT+ Fortran source with investigate_source, before "
                "shell or web search. Pass the question, or an exact name as target. Use the "
                "calls in `next` for omitted evidence instead of searching again. The other "
                "tools return complete results for one lookup. Scanner warnings are advisory "
                "structure checks, not proof that the source compiles."
            )
        if source_note:
            instructions = f"{instructions}\n\n{source_note}"
        result: dict = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "swatplus-source", "version": __version__},
            "instructions": instructions,
        }
    elif method == "tools/list":
        result = {"tools": tool_specs(investigate)}
    elif method == "tools/call":
        params = request.get("params", {})
        name = params.get("name")
        args = params.get("arguments", {})
        # A bad call must not take the server down with it. dispatch() splats
        # the caller's arguments straight into the tool, so one wrong keyword
        # -- `query` where the tool takes `text`, which a client guesses on its
        # first try -- raised TypeError out through serve() and killed the
        # process. The client saw its tools vanish mid-session with no error.
        try:
            payload = dispatch(index, name, args, investigate)
        except Exception as exc:  # noqa: BLE001 -- the whole point is to not exit
            if rid is None:
                return None
            takes = accepted_arguments(name, investigate)
            detail = f"{type(exc).__name__}: {exc}"
            if takes:
                detail += f". {name} accepts: {', '.join(takes)}"
            return {
                "jsonrpc": "2.0", "id": rid,
                "error": {"code": INVALID_PARAMS, "message": detail},
            }
        file_summary = name == "file_io" and args.get("summary") is True
        if not compact or name in {"batch", "investigate_source", "output_column", "record_operators", "trace_variable"}:
            text = json.dumps(payload, separators=(",", ":"))
        elif file_summary:
            text = _render_file_io_summary(payload)
        else:
            text = render_compact(payload)
        content = [{"type": "text", "text": text}]
        # These two carry their own advisories, inside their size limits.
        warning_rows = [] if name in {"batch", "investigate_source"} else _tool_warnings(index, name, args, payload)
        if warning_rows:
            warning_payload = {"scanner_warnings": warning_rows}
            warning_text = (
                render_compact(warning_payload) if compact
                else json.dumps(warning_payload, separators=(",", ":"))
            )
            content.append({"type": "text", "text": warning_text})
        result = {"content": content}
    elif rid is None:
        return None
    else:
        result = {}

    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid, "result": result}


class Current:
    """Keep an explicitly live source or facts file current between requests.

    MCP clients normally keep one server process alive across many edits. A
    server that only loads at startup can therefore return a stale answer that
    looks completely valid. Explicit ``--facts`` mode watches the file's size
    and nanosecond mtime; source mode fingerprints the working Fortran tree.

    When neither path is supplied, the index is a package-bundled release
    snapshot and intentionally remains static. Its provenance path names the
    machine that built it and must never be treated as a live checkout.
    """

    def __init__(self, index: SourceIndex, *, facts: Path | None = None,
                 source: Path | None = None, corpus: Path | None = None,
                 fallback_reason: str | None = None) -> None:
        if facts is not None and source is not None:
            raise ValueError("facts and source modes are mutually exclusive")
        self._index = index
        self._facts = facts
        self._source = source
        self._corpus = corpus
        self._fallback_reason = fallback_reason
        self._stamp = self._facts_stamp()
        self._stale_message: str | None = None

    @property
    def source_note(self) -> str:
        """One line naming what this server is answering from.

        Sent once, in the initialize response, so a client knows which tree it
        is reading before its first question rather than only if it thinks to
        call ``provenance``. A server aimed at the wrong checkout answers
        confidently, correctly, and about code the caller is not looking at;
        nothing in a tool result gives that away. It cost a real investigation
        before this existed.

        Once per session, not per call, so the warning is free at the scale
        that matters.
        """

        prov = self._index.provenance
        commit = (prov.source_commit or "unknown")[:12]
        if self._source is not None:
            return (
                f"Source: {prov.source_path} at commit {commit}, re-read "
                "whenever that tree changes. Confirm it is the checkout you "
                "are reasoning about before quoting any file and line."
            )
        if self._facts is not None:
            return (
                f"Source: the facts file {self._facts}, built from "
                f"{prov.source_path} at commit {commit}. It does not follow "
                "edits to any checkout."
            )
        note = (
            "Source: the snapshot bundled with Tamandua -- SWAT+ "
            f"{prov.source_describe or 'unknown'} at commit {commit}. This is "
            "a fixed release rather than a working tree, and the path recorded "
            "in its provenance names the machine that built it."
        )
        return f"{note} {self._fallback_reason}" if self._fallback_reason else note

    @property
    def stale_message(self) -> str | None:
        """Why a live source answer is unavailable, if candidate rebuild failed."""

        return self._stale_message

    def _facts_stamp(self) -> tuple[int, int] | None:
        if self._facts is None:
            return None
        try:
            stat = self._facts.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def get(self) -> SourceIndex:
        """Return the newest complete index available right now."""
        try:
            if self._facts is not None:
                stamp = self._facts_stamp()
                if stamp is not None and stamp != self._stamp:
                    refreshed = load_snapshot(self._facts)
                    self._index = refreshed
                    self._stamp = stamp
            elif self._source is not None:
                fingerprint = self._index.provenance.source_fingerprint
                if source_fingerprint(self._source) != fingerprint:
                    self._index = build_source_index(self._source, self._corpus)
                    self._stale_message = None
                else:
                    self._stale_message = None
        except (IndexError_, OSError) as exc:
            # A rebuild can briefly expose a truncated file, and a checkout can
            # be between states. Keep the last complete index for recovery, but
            # never serve it as though it describes the changed live source.
            if self._source is not None:
                self._stale_message = (
                    "live source changed, but its replacement index could not "
                    f"be built: {exc}. No source answer was returned; retry "
                    "after the source is readable and structurally indexable."
                )
        return self._index


def serve(index: SourceIndex | Current, stdin=sys.stdin, stdout=sys.stdout,
          compact: bool = False, investigate: bool = False) -> None:
    current = index if isinstance(index, Current) else Current(index)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        request = json.loads(line)
        index = current.get()
        if current.stale_message and request.get("method") == "tools/call":
            rid = request.get("id")
            response = None if rid is None else {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": current.stale_message}],
                    "isError": True,
                },
            }
        else:
            response = handle(index, request, compact, current.source_note, investigate)
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


def auto_source(corpus: Path | None = None) -> Current:
    """Serve the working directory when it is a SWAT+ checkout, else the bundle.

    ``corpus`` pins the parser to build with and says nothing about which tree
    to read, so passing it must not disable the choice made here. Letting it do
    so broke the one config this feature exists for -- pin the parser once,
    since it is the same for every project, and let the source follow whatever
    is open.

    An editor starts an MCP server inside the project it has open; a desktop
    chat app has no project and starts somewhere neutral. Deciding from the
    working directory therefore lands on the right answer in both, and needs no
    path written into any client's config -- which matters because a written
    path is precisely what goes stale. One config pointed at a checkout that
    had since been superseded served months-old source under a different branch
    for a whole investigation, and every answer it gave was internally correct.

    Falls back rather than failing when the tree cannot be indexed: a caller who
    merely happens to be sitting in a SWAT+ checkout, without the parser
    installed, is better served by the bundled release than by a dead server.
    ``source_note`` then says both what is being served and why.
    """

    cwd = Path.cwd()
    if looks_like_swatplus(cwd):
        try:
            index = build_source_index(None, corpus)
        except IndexError_ as exc:
            return Current(load_bundled_snapshot(), fallback_reason=(
                f"The working directory {cwd} is a SWAT+ checkout, but it "
                f"could not be indexed ({exc}), so the bundled snapshot is "
                "answering instead."
            ))
        return Current(index, source=Path(index.provenance.source_path),
                       corpus=corpus)
    return Current(load_bundled_snapshot())


def load_bundled_snapshot() -> SourceIndex:
    """Load the release snapshot shipped inside the Tamandua package."""
    resource = resources.files("tamandua").joinpath(BUNDLED_FACTS)
    if not resource.is_file():
        raise IndexError_(
            "no bundled SWAT+ facts file is installed; pass --facts or "
            "--source"
        )
    with resources.as_file(resource) as path:
        return load_snapshot(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=None,
                        help="build from this SWAT+ checkout (default: "
                             "$SWATPLUS_SOURCE, else the working directory "
                             "when it is a checkout, else the bundled "
                             "snapshot)")
    parser.add_argument("--corpus", type=Path, default=None,
                        help="swatplus-reference-corpus checkout (default: $SWATPLUS_REFERENCE_CORPUS)")
    parser.add_argument("--facts", type=Path, default=None, metavar="FILE",
                        help="serve this prebuilt facts JSON (default: the "
                             "snapshot bundled with Tamandua)")
    parser.add_argument("--compact", action="store_true",
                        help="return pipe-delimited rows instead of JSON")
    parser.add_argument("--investigate", action="store_true",
                        help="also offer investigate_source, one short cited reply per "
                             "question (off by default)")
    args = parser.parse_args(argv)
    current: Current
    try:
        if args.facts is not None:
            index = load_snapshot(args.facts)
            current = Current(index, facts=args.facts)
        elif args.source is not None or os.environ.get("SWATPLUS_SOURCE"):
            # Only a source pin takes this path. --corpus names the parser to
            # build *with*, never the tree to read, so it must not decide where
            # the source comes from -- it did, and that silently disabled the
            # automatic choice for the obvious config: a client that pins the
            # parser once and leaves the source to the working directory.
            index = build_source_index(args.source, args.corpus)
            # build_source_index resolves repo roots to the actual Fortran
            # directory; provenance records exactly what must be fingerprinted.
            current = Current(index, source=Path(index.provenance.source_path),
                              corpus=args.corpus)
        else:
            # No explicit pin: decide from the working directory, so one
            # identical config serves an editor open on a checkout and a
            # desktop app with no project at all.
            current = auto_source(args.corpus)
    except IndexError_ as exc:
        parser.exit(2, f"error: {exc}\n")
    serve(current, compact=args.compact, investigate=args.investigate)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
