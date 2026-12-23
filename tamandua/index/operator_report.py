"""An offline report on accumulated, averaged and reset records.

``swatplus-operators --module carbon_module`` (or ``python -m
tamandua.index.operator_report``) reads a facts file -- the bundled one by
default -- and writes, with neither the parser nor the source present:

* each operator function, what it does to every field, and what it leaves out;
* each finding at each call, as ``needs_review``, ``explained`` or ``unknown``;
* each record's own history: where it is accumulated, averaged, output, reset
  to a zero record and deallocated, with the guards written around each.

It is a reading list, not a verdict. See :mod:`tamandua.index.operator_effects`
for what the three words mean and what is not looked at.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from tamandua.index.build import IndexError_, SourceIndex, field_path
from tamandua.index.layouts_cli import _load
from tamandua.index.operator_effects import (
    EXPLAINED, LIMITS, NEEDS_REVIEW, NOT_INDEXED, UNKNOWN, _guards, _location,
    call_site, effects_json, function_effects, statement_at,
)
from tamandua.index.reads import _assignment

REPORT_FORMAT = "1"
_ZERO = re.compile(r"[-+]?0*\.?0*(?:[ed][+-]?\d+)?", re.IGNORECASE)


def _zero_record(index: SourceIndex, name: str) -> str | None:
    """Where a module record that only ever holds zero defaults is declared.

    ``hrcz`` in ``hrc_m(j) = hrcz``: nothing assigns it, reads into it or
    passes it to a routine, and every component of its type defaults to zero.
    """
    assert index.operators is not None
    declared = index.module_variables_named(name)
    if "%" in name or len(declared) != 1 or not index.reads_indexed:
        return None
    kind = re.match(r"\s*type\s*\(\s*(\w+)", declared[0].vartype or "", re.IGNORECASE)
    records = [item for item in index.operators.types.values() if kind and item.name.lower() == kind.group(1).lower()]
    if len(records) != 1 or not all(
            part.initial is not None and _ZERO.fullmatch(part.initial.strip()) for part in records[0].components):
        return None

    def touched(path: str) -> bool:
        return path == name or path.startswith(f"{name}%")

    if any(touched(path) for path in index.writers) or any(touched(path) for path in index._writer_paths().reads) \
            or any(touched(path) and any(item.kind == "call_argument" for item in items)
                   for path, items in index.reads.items()):
        return None
    return f"{declared[0].module}:{declared[0].line}"


def _event(index: SourceIndex, kind: str, procedure: str, line: int, **more: Any) -> dict[str, Any]:
    status, guards = _guards(index, procedure, line)
    row = {"event": kind, "at": _location(index, procedure, line), "procedure": procedure, **more}
    if guards:
        row["guards"] = [f"{item.statement} (line {item.line})" for item in guards]
    if status != "available":
        row["guards_status"] = status
    return row


def record_history(index: SourceIndex, path: str) -> dict[str, Any]:
    """Every indexed whole-record event on one variable, by file and line."""
    facts = index.operators
    assert facts is not None
    events: list[dict[str, Any]] = []
    by_operator: set[tuple[str, int]] = set()
    names = {"+": "accumulate", "-": "subtract", "*": "scale", "/": "average", "//": "average"}
    for use in facts.uses:
        if not use.target or field_path(use.target) != path:
            continue
        own = path in (field_path(use.left or ""), field_path(use.right))
        kind = names.get(use.operator, "combine") if own else "combine"
        if use.operator == "=" or (not own and (use.procedure.lower(), use.line) in by_operator):
            continue
        by_operator.add((use.procedure.lower(), use.line))
        events.append(_event(index, kind, use.procedure, use.line, statement=statement_at(index, use),
                             function=use.function or f"unresolved: {use.reason}"))
    for item in index.writer_statements.get(path, ()):
        assigned = _assignment(re.sub(r"^\d+\s+", "", item.raw))
        if (item.procedure.lower(), item.line) in by_operator:
            continue
        source = field_path(assigned[2]) if assigned else None
        zero = _zero_record(index, source) if source else None
        events.append(_event(index, "reset" if zero else "replace", item.procedure, item.line, statement=item.raw,
                             **({"zero_record": f"{source} ({zero}), all zero defaults and never assigned"}
                                if zero else {})))
    for item in index.reads.get(path, ()):
        if item.kind == "output":
            events.append(_event(index, "output", item.procedure, item.line, to=item.detail))
    for item in facts.allocations:
        if field_path(item.variable) == path:
            events.append(_event(index, item.action, item.procedure, item.line))
    events.sort(key=lambda row: (row["at"].rpartition(":")[0], int(row["at"].rpartition(":")[2])))
    counts = Counter(row["event"] for row in events)
    observations = []

    def observe(disposition: str, text: str) -> None:
        observations.append({"disposition": disposition, "message": text})

    if counts["accumulate"] and not counts["reset"]:
        if counts["deallocate"]:
            observe(EXPLAINED, "Accumulated and never reset to a zero record, but deallocated.")
        elif counts["replace"]:
            observe(UNKNOWN, "Accumulated; replaced by a value that is not known to be a zero record.")
        else:
            observe(UNKNOWN, "Accumulated with no reset found. Whether one is needed depends on when it runs.")
    if counts["average"] and not counts["accumulate"]:
        observe(UNKNOWN, "Averaged with no accumulation into the same variable found.")
    if counts["accumulate"] and not counts["output"]:
        onward = any(item.kind != "output" and item.detail != path for item in index.reads.get(path, ()))
        observe(UNKNOWN if onward else EXPLAINED, "Never output as a whole record; "
                + ("read elsewhere." if onward else "nothing else reads it either."))
    averaged = Counter((row["procedure"], row["function"], tuple(row.get("guards", ())))
                       for row in events if row["event"] == "average")
    for (procedure, function, _), times in averaged.items():
        if times > 1:
            observe(NEEDS_REVIEW, f"{function} is applied {times} times in {procedure} under the same guards.")
    return {"record": path, "counts": dict(sorted(counts.items())), "observations": observations, "events": events}


def _record_type(index: SourceIndex, use: Any) -> str:
    kind = next((kind for kind in (use.left_type, use.right_type) if kind and "%" in kind), "")
    return kind.partition("(")[0]


def operator_report(index: SourceIndex, *, module: str = "", function: str = "", record: str = "",
                    procedure: str = "") -> dict[str, Any]:
    """The whole report as data. Every filter narrows it; none means everything.

    ``module`` keeps the functions a module binds and the records of its types,
    ``procedure`` the calls one routine makes, ``record`` one variable.
    """
    facts = index.operators
    provenance = index.provenance
    scope = {key: value for key, value in (("module", module), ("function", function), ("record", record),
                                           ("procedure", procedure)) if value}
    head = {"report_format": REPORT_FORMAT, "source_version": provenance.source_describe,
            "source_commit": provenance.source_commit, "source_fingerprint": provenance.source_fingerprint,
            "parser_commit": provenance.parser_commit, "index_format": provenance.format_version,
            "scope": scope or "all operator functions"}
    if facts is None:
        return {**head, "status": NOT_INDEXED}
    wanted = {key: value.strip().lower() for key, value in scope.items()}
    path = field_path(record) if record else None

    def chosen(use: Any) -> bool:
        if "module" in wanted and not _record_type(index, use).startswith(f"{wanted['module']}%"):
            return False
        if "function" in wanted and wanted["function"] not in (
                (use.function or "").lower(), *(name.lower() for name in use.candidates)):
            return False
        if "procedure" in wanted and use.procedure.lower() != wanted["procedure"]:
            return False
        return path is None or bool(use.target and field_path(use.target) == path)

    uses = [use for use in facts.uses if chosen(use)]
    names = {(use.function or "").lower() for use in uses}
    if path is None and "procedure" not in wanted:
        names |= {name for name, item in facts.functions.items()
                  if ("module" not in wanted or (item.module or "").lower() == wanted["module"])
                  and ("function" not in wanted or name == wanted["function"])}
    functions = []
    totals: Counter[str] = Counter()
    for name in sorted(names & facts.functions.keys()):
        effects = function_effects(index, name)
        if effects is None:
            continue
        item = effects_json(index, effects)
        functions.append(item)
        totals.update(finding["disposition"] for finding in item["findings"])
    records = sorted({found for use in uses if use.target and use.role == "assignment"
                      and (found := field_path(use.target))})
    histories = [record_history(index, name) for name in records]
    return {
        **head, "status": "indexed" if index.reads_indexed else "partial: these facts carry no RHS sidecar, so "
                                                                "statements, outputs and resets are missing",
        "summary": {
            "functions": len(functions), "operator_uses": len(uses),
            "resolved": sum(use.resolved for use in uses), "unresolved": sum(not use.resolved for use in uses),
            "records": len(histories),
            "findings": {key: totals[key] for key in (NEEDS_REVIEW, UNKNOWN, EXPLAINED)}},
        "functions": functions, "records": histories,
        "unresolved": [{"at": call_site(index, use), "left": use.left, "left_type": use.left_type,
                        "right": use.right, "right_type": use.right_type, "reason": use.reason,
                        "possible": list(use.candidates)} for use in uses if not use.resolved],
        "not_examined": [{"at": _location(index, item.procedure, item.line), "reason": item.reason}
                         for item in facts.gaps if not wanted or item.procedure.lower() == wanted.get("procedure")],
        "limits": list(LIMITS),
    }


# ------------------------------------------------------------------ markdown


def _code(text: Any) -> str:
    return f"`{str(text).replace('|', chr(92) + '|')}`"


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers),
            *("| " + " | ".join(row) + " |" for row in rows), ""]


def _what(row: dict[str, Any]) -> str:
    parts = [_code(row["statement"])] if "statement" in row else []
    if "function" in row:
        parts.append(f"calls {_code(row['function'])}")
    if row.get("to"):
        parts.append(f"to {_code(row['to'])}")
    if "zero_record" in row:
        parts.append(f"copies {row['zero_record']}")
    return " ".join(parts) or "-"


def _short_guard(text: str) -> str:
    """A one-line ``if`` carries its whole statement; the table needs its test."""
    statement, _, line = text.rpartition(" (line ")
    return text if len(statement) <= 90 else f"{statement[:87]}... (line {line}"


def render_markdown(report: dict[str, Any]) -> str:
    """The report as Markdown, findings that need review first."""
    scope = report["scope"]
    lines = ["# Whole-record operators", "",
             f"SWAT+ {report['source_version']} at {_code(report['source_commit'])}, fingerprint "
             f"{_code(report['source_fingerprint'])}, parser {_code(report['parser_commit'])}, index format "
             f"{report['index_format']}. Scope: "
             + (", ".join(f"{key} {_code(value)}" for key, value in scope.items())
                if isinstance(scope, dict) else scope) + ".", ""]
    if "summary" not in report:
        return "\n".join([*lines, report["status"], ""])
    summary = report["summary"]
    if report["status"] != "indexed":
        lines += [f"**{report['status']}.**", ""]
    lines += ["A reading list from static source evidence, not a list of model errors.", "",
              *(f"- {limit}" for limit in report["limits"]), ""]
    found = summary["findings"]
    lines += _table(["", "count"], [
        ["Operator functions", str(summary["functions"])],
        ["Uses resolved to a function", str(summary["resolved"])],
        ["Uses left unresolved", str(summary["unresolved"])],
        ["Findings needing review", str(found[NEEDS_REVIEW])],
        ["Findings the index cannot decide", str(found[UNKNOWN])],
        ["Findings with an indexed explanation", str(found[EXPLAINED])]])
    titles = {NEEDS_REVIEW: "Needs review", UNKNOWN: "Not decided", EXPLAINED: "Explained"}
    for disposition, title in titles.items():
        entries = [(item, finding) for item in report["functions"] for finding in item["findings"]
                   if finding["disposition"] == disposition]
        if not entries:
            continue
        lines += [f"## {title}", ""]
        for item, finding in entries:
            lines += [f"### {_code(item['function'])}: {_code(finding['field'])}", "",
                      f"{finding['message']} Bound to operator {_code(' '.join(item['operators']))} at "
                      f"{', '.join(map(_code, item['interface_at']))}.", ""]
            lines += [f"- {_code(row['at'])} {_code(row['statement'])}" for row in finding["evidence"]]
            statements = {row["at"]: row["statement"] for row in item["call_sites"]}
            for site in finding["sites"]:
                where = f"called at {_code(site['at'])} {_code(statements.get(site['at'], ''))}: " \
                    if "at" in site else ""
                output = f" Output at {_code(site['output_at'])}." if "output_at" in site else ""
                lines.append(f"- *{site['disposition'].replace('_', ' ')}*, {where}{site['reason']}{output}")
            lines.append("")
    if report["unresolved"]:
        lines += ["## Unresolved uses", "", "A possible function here is not a call.", ""]
        lines += _table(["site", "left", "right", "reason", "possible"], [
            [_code(row["at"]), _code(f"{row['left']}: {row['left_type']}"), _code(f"{row['right']}: {row['right_type']}"),
             str(row["reason"]), ", ".join(map(_code, row["possible"])) or "none"] for row in report["unresolved"]])
    lines += ["## Functions, field by field", "",
              "`carry` copies an operand's value unchanged, which is how SWAT+ keeps a state such as a width or "
              "a storage out of an average.", ""]
    for item in report["functions"]:
        groups: dict[str, list[str]] = defaultdict(list)
        for row in item["fields"]:
            groups[", ".join(row["operations"]) or row["status"]].append(row["field"])
        lines += [f"### {_code(item['function'])} {item['at']}", "",
                  f"Operator {_code(' '.join(item['operators']))}, returns {_code(item['result']['type'])}, "
                  f"{item['field_count']} fields, {len(item['call_sites'])} calls.", ""]
        lines += [f"- {operation}: {', '.join(map(_code, fields))}" for operation, fields in sorted(groups.items())]
        lines += [f"- Note: {note}" for note in item["notes"]]
        lines.append("")
    if report["records"]:
        lines += ["## Records", "", "Order is by file and line. It is not the order a run takes.", ""]
    for item in report["records"]:
        lines += [f"### {_code(item['record'])}", ""]
        lines += [f"- *{row['disposition'].replace('_', ' ')}*: {row['message']}" for row in item["observations"]]
        lines += [""] if item["observations"] else []
        lines += _table(["event", "at", "what", "guards"], [
            [row["event"], _code(row["at"]), _what(row),
             "<br>".join(_code(_short_guard(text)) for text in row.get("guards", ())) or row.get("guards_status", "none")]
            for row in item["events"]])
    return "\n".join(lines).rstrip() + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="swatplus-operators", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--facts", type=Path, default=None,
                        help="facts file from swatplus-build (default: the snapshot bundled with this package)")
    parser.add_argument("--module", default="", help="only this module's operators, e.g. carbon_module")
    parser.add_argument("--function", default="", help="only this operator function, e.g. carbon_residue_gl_div")
    parser.add_argument("--record", default="", help="only this record variable, e.g. hrc_a")
    parser.add_argument("--procedure", default="", help="only calls made in this routine, e.g. hru_carbon_output")
    parser.add_argument("--json", action="store_true", help="write JSON instead of Markdown")
    parser.add_argument("--out", type=Path, default=None, help="write here (default: standard output)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        index = _load(args.facts)
    except (IndexError_, OSError, ValueError) as exc:
        parser.exit(2, f"error: {exc}\n")
    report = operator_report(index, module=args.module, function=args.function, record=args.record,
                             procedure=args.procedure)
    text = json.dumps(report, indent=1) + "\n" if args.json else render_markdown(report)
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8", newline="\n")
        print(f"report   {args.out}")
    if "summary" not in report:
        parser.exit(1, f"error: operators are {NOT_INDEXED}\n")
    if not report["functions"] and not report["summary"]["operator_uses"]:
        parser.exit(1, "error: nothing in the facts matches that selection\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
