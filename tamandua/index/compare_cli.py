"""Command line for ``swatplus-compare``: what changed between two SWAT+ versions.

    swatplus-build --source <old checkout> --facts old/swatplus-facts.json
    swatplus-build --source <new checkout> --facts new/swatplus-facts.json
    swatplus-compare --old old/swatplus-facts.json --new new/swatplus-facts.json

Writes Markdown, or the whole comparison with ``--json``. ``--old`` defaults
to the release bundled with this package. Build both with the same parser.
Needs neither the parser nor a checkout itself.

Add a dataset and a DataSelector server to see which of its files and rows the
two versions read differently (reads only; nothing is run):

    swatplus-compare ... --dataset <TxtInOut copy> --dataselector <mcp-server.js>

Exit status: 0 when the comparison was made, whatever it found; 1 when a
requested section or the dataset check could not be made, or nothing matched
the filters (the report still says why); 2 when an input could not be read.
"""

from __future__ import annotations

import argparse
import json
import sys
from importlib import resources
from pathlib import Path
from typing import Any

from tamandua.index.build import IndexError_
from tamandua.index.compare import NOT_COMPARED, SECTIONS, SURROUNDINGS, compare_indexes, load_side
from tamandua.index.dataset_check import DEFAULT_TIMEOUT, DatasetCheckError, compare_dataset, dataselector
from tamandua.index.layouts_cli import BUNDLED_FACTS
from tamandua.index.operator_report import _code, _table

#: Rows of one Markdown list. The JSON is never cut.
MAX_ROWS = 40


def _some(rows: list[str], what: str) -> list[str]:
    if len(rows) <= MAX_ROWS:
        return rows
    return [*rows[:MAX_ROWS], f"- ... and {len(rows) - MAX_ROWS} more {what}; use `--json` or a filter for all."]


def _counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{value} {key.replace('_', ' ')}" for key, value in counts.items()) or "none"


def _fills(rows: list[dict[str, Any]], limit: int = 6) -> str:
    """What each value of a data line filled, and fills now."""
    shown = "; ".join(f"value {row['position']} {_code(row['old']) if row['old'] else 'not read'} -> "
                      f"{_code(row['new']) if row['new'] else 'not read'}" for row in rows[:limit])
    return shown + (f"; and {len(rows) - limit} more" if len(rows) > limit else "")


def _column(item: Any) -> str:
    if not isinstance(item, dict):
        return "; ".join(item) or "none" if isinstance(item, list) else str(item)
    if "vartype" not in item:
        return f"{_code(item['file'])} {_code(item['path'])} ({', '.join(item['evidence'])})"
    extra = [str(item["vartype"])] + ([f"default {item['default']}"] if item["default"] is not None else []) \
        + ([f"repeats {item['repeat']}"] if "repeat" in item else [])
    return f"value {item['position']} {_code(item['path'])} ({', '.join(extra)})"


def _change(item: dict[str, Any]) -> str:
    kind = item["change"].replace("_", " ")
    if item["change"] == "documentation":
        text = f"{_code(item['new']['path'])}: \"{item['described']['old']}\" is now \"{item['described']['new']}\""
    elif item["change"] == "repeated_column":
        before, now = (", ".join(map(str, item[key])) for key in ("old_positions", "new_positions"))
        text = f"{_code(item['column']['path'])} was read at values {before} and is now read at values {now}"
    elif "old" in item and "new" in item:
        text = f"{_column(item['old'])} is now {_column(item['new'])}"
    else:
        text = _column(item.get("new", item.get("old")))
    column = f"{_code(item['column']['path'])} to " if "column" in item and item["change"] != "repeated_column" else ""
    after = item.get("downstream") or {}
    used = f". Used by {', '.join(after['read_by'])}" + (
        f" and {after['omitted_procedures']} more" if after["omitted_procedures"] else "") + f" ({after['label']})" \
        if after.get("read_by") else ""
    return f"- *{kind}*: {column}{text}{'. ' + item['reason'] if 'reason' in item else ''}{used}"


def _record_line(item: dict[str, Any]) -> str:
    return f"{_code(item['at'])} ({item['role']}, {item['columns']} columns)"


def _inputs(report: dict[str, Any]) -> list[str]:
    lines = [f"Files: {_counts(report['summary']['files'])}.", ""]
    for row in report["files"]:
        if row["status"] == "not_comparable":
            continue
        title = f"### {_code(row['file'])}: {row['status'].replace('_', ' ')}"
        lines += [title, ""]
        if "old_file" in row:
            lines += [f"Possibly {_code(row['old_file'])} before: {row['basis']}.", ""]
        for other in [*row.get("possibly_now", ()), *row.get("possibly_from", ())]:
            lines.append(f"- Possibly related to {_code(other['file'])}: {other['basis']}.")
        if row["status"] in ("added", "removed"):
            lines.append(f"- Read at {', '.join(map(_code, row['read_at'][:6]))}"
                         + (f" and {len(row['read_at']) - 6} more" if len(row["read_at"]) > 6 else ""))
        if "lines_before_data" in row:
            before = row["lines_before_data"]
            lines.append(f"- *lines before data*: {len(before['old'])} are now {len(before['new'])}")
        for record in row.get("records", ()):
            if not record["changes"]:
                continue
            lines.append(f"- Record {_record_line(record['old'])} is now {_record_line(record['new'])}, matched by: "
                         f"{record['matched_by']}." + (f" Affects {record['affected_rows']}." if "affected_rows" in record
                                                       else ""))
            lines += [f"  {_change(item)}" for item in record["changes"]]
            if record.get("columns_shifted"):
                lines.append(f"  - {record['columns_shifted']} other columns keep their order and only shift position.")
        lines += [f"- *record removed*: {_record_line(item)}" for item in row.get("removed_records", ())]
        lines += [f"- *record added*: {_record_line(item)}" for item in row.get("added_records", ())]
        lines += [f"- Note: {note}" for note in row.get("notes", ())]
        lines.append("")
    unknown = [row["file"] for row in report["files"] if row["status"] == "not_comparable"]
    if unknown:
        lines += [f"Read by at least one version, but no columns could be derived: {', '.join(map(_code, unknown))}.", ""]
    unsure = [row["file"] for row in report["moved"] if any("guards_not_determined" in item for item in row["records"])]
    same = [row["file"] for row in report["moved"] if row["file"] not in unsure]
    if same:
        lines += ["Only the line of the read statement moved, with the same columns, defaults, links and guards: "
                  f"{', '.join(map(_code, same))}.", ""]
    unsure += report["unchanged_guards_not_determined"]
    if unsure:
        lines += ["The same columns, defaults and links, but whether the conditions around the read changed is not "
                  f"determined: {', '.join(map(_code, unsure))}.", ""]
    return lines


def _statement(item: dict[str, Any]) -> str:
    return f"{_code(item['at'])} {_code(item['statement'])}"


def _writers(report: dict[str, Any]) -> list[str]:
    summary = report["summary"]
    lines = [f"{summary['matched_same_line'] + summary['matched_moved']} assignments have the same text in both versions: "
             f"{summary['matched_same_line']} on the same line, {summary['matched_moved']} on another.", ""]
    around = summary["matched_surroundings"]
    if around is None:
        lines += ["Whether the conditions around them changed is not known from these facts.", ""]
    else:
        lines += ["Same text is not the same behaviour. What surrounds them in their routine:", ""]
        lines += _surroundings([("same line", around["same_line"]), ("another line", around["moved"])])
        if any(_changed(item) for item in around.values()):
            lines += ["The changed ones are in the guards section.", ""]
    lines += [f"- {scope}: {_counts(counts)}" for scope, counts in summary["changes"].items()] + [""]
    rows = []
    for row in report["variables"]:
        if row["scope"] not in ("shared", "mixed"):
            continue
        for item in row["changes"]:
            sides = " is now ".join(_statement(item[side]) for side in ("old", "new") if side in item)
            rows.append(f"- {_code(row['variable'])} *{item['change']}*: {sides}")
    return [*lines, *_some(rows, "changes to shared variables"), ""]


def _changed(tally: dict[str, int]) -> int:
    return tally["total"] - tally["same"] - tally["not_determined"]


def _surroundings(rows: list[tuple[str, dict[str, int]]]) -> list[str]:
    return _table(["", "same conditions and loops", "conditions changed", "loops changed", "both changed", "not determined",
                   "total"], [[name, *(str(tally[key]) for key in (*SURROUNDINGS, "total"))] for name, tally in rows])


def _guards(report: dict[str, Any]) -> list[str]:
    summary = report["summary"]
    pairs, unpaired = summary["pairs"], summary["unpaired"]
    lines = ["Statements paired between the versions, by what surrounds them:", ""]
    lines += _surroundings([
        ("assignment, same text", pairs["assignment"]["same_text"]),
        ("assignment, text also changed", pairs["assignment"]["only_one_left"]),
        ("assignment, same text in another routine", pairs["assignment"]["same_text_other_routine"]),
        ("call, same routine called", pairs["call"]["same_text"])])
    lines += ["*Text also changed* is an inference: it was the only assignment to that variable left unmatched in the "
              "routine on each side.", ""]
    if summary["not_determined"]:
        lines += [f"Not determined means {report['not_determined']['reason']}.", ""]
    if unpaired["removed"] or unpaired["added"]:
        lines += [f"{unpaired['removed']} removed and {unpaired['added']} added assignments have no counterpart; see the "
                  "writers section.", ""]
    if report["unpaired"]:
        rows = [f"- {_code(item['variable'])} in {_code(item['procedure'])}, conditions "
                f"{'differ' if item['surroundings'] == 'differ' else 'not determined'}: "
                f"old {'; '.join(map(_statement, item['old']))}, new {'; '.join(map(_statement, item['new']))}"
                for item in report["unpaired"]]
        lines += [f"In {len(rows)} cases several such assignments to one variable are in one routine, so an edit of a "
                  "statement together with its condition is possible but which became which is not known:", "",
                  *_some(rows, "cases"), ""]
    joint = [item for item in report["changes"] if item["matched_by"] == "only_one_left"]
    if joint:
        rows = [f"- {_code(item['variable'])}: {_statement(item['old'])} is now {_statement(item['new'])}" for item in joint]
        lines += ["The condition or loop and the assignment both changed:", "", *_some(rows, "assignments"), ""]
    if not report["conditions"]:
        return [*lines, "No condition or loop is known to have changed around a paired statement.", ""]
    lines += ["One edited condition surrounds many statements, so these are grouped by the condition or loop that changed.",
              ""]
    rows = [f"- {_code(item['old_procedure']) + ' to ' if 'old_procedure' in item else ''}{_code(item['procedure'])} "
            f"{item['what']}, {item['statements']} statement{'s' if item['statements'] != 1 else ''}"
            + (f" ({item['statements_also_changed']} also edited)" if item["statements_also_changed"] else "")
            + f" from {_code(item['first_at']['new'])}: "
            f"{' and '.join(map(_code, item['old'])) or 'none'} is now {' and '.join(map(_code, item['new'])) or 'none'}"
            for item in report["conditions"]]
    return [*lines, *_some(rows, "conditions"), ""]


def _operators(report: dict[str, Any]) -> list[str]:
    summary = report["summary"]
    lines = [f"Functions: {_counts(summary['functions'])}. Uses: {_counts(summary['uses'])}.", ""]
    for item in report["functions"]:
        if item["change"] in ("added", "removed"):
            lines.append(f"- {_code(item['function'])} *{item['change']}* at {_code(item['at'])}, {len(item['calls'])} calls")
            continue
        lines.append(f"- {_code(item['function'])} *{item['change'].replace('_', ' ')}*, {_code(item['old']['at'])} is now {_code(item['new']['at'])}, "
                     f"{len(item['new']['calls'])} calls")
        for field in item["fields"]:
            sides = [(f"{field[side]['status']} {', '.join(field[side]['operations'])}".strip() if side in field else "absent")
                     for side in ("old", "new")]
            lines.append(f"  - {_code(field['field'])} {field['change'].replace('_', ' ')}: {sides[0]} is now {sides[1]}")
    rows = [f"- {_code(item['function'])} {_code(item['field'])} {item['kind'].replace('_', ' ')} *{item['change']}*: "
            f"{(item.get('new') or item['old'])['message']}" for item in report["findings"]]
    return [*lines, "", *([report["findings_note"], "", *_some(rows, "findings"), ""] if rows else [])]


def _dataset(report: dict[str, Any]) -> list[str]:
    if "error" in report:
        return [f"**Not made.** {report['error']}", ""]
    summary = report["summary"]
    lines = [f"{_code(report['dataset']['dir'])}, judged twice by {report['tool']}.", ""]
    lines += _table(["", "status", "summary"], [[side, report[side]["status"], report[side]["summary"]]
                                               for side in ("old", "new")])
    lines += [f"{summary['files_read_differently']} files present in the dataset are read differently, "
              f"{summary['rows_read_differently']} counted rows in all.", ""]
    rows = []
    for item in report["files"]:
        if item["old"]["reason"] == "missing":
            continue
        affected = item.get("affected") or {}
        note = "still parses, but into other variables" if item.get("silent") else item.get("not_determined", "")
        rows.append([_code(item["file"]), ", ".join(item["source"]["changes"]).replace("_", " ") or "none",
                     str(affected.get("rows") if affected.get("rows") is not None else affected.get("why", "-")),
                     *(f"{item[side]['outcome']}" + (f" ({item[side]['reason']})" if item[side]["reason"] else "")
                       + (f", {item[side]['short_rows']} short" if item[side]["short_rows"] else "")
                       + (f", {item[side]['bad_value_rows']} unreadable" if item[side]["bad_value_rows"] else "")
                       for side in ("old", "new")), note])
    lines += _table(["file", "source change", "rows", "old", "new", "note"], rows) if rows else []
    fills = [f"- {_code(item['file'])}, record read at {_code(place['new_at'])}: {_fills(place['now_fills'])}"
             + (f" ({place['position_note']})" if "position_note" in place else "")
             for item in report["files"] if item["old"]["reason"] != "missing"
             for place in item["source"].get("positions", ()) if place["now_fills"]]
    if fills:
        lines += ["What each value on those lines filled, and fills now:", "", *_some(fills, "records"), ""]
    if summary["changed_but_missing"]:
        lines += [f"Named by the dataset but absent from it: {', '.join(map(_code, summary['changed_but_missing']))}.", ""]
    if "file_cio" in report:
        lines += [f"`file.cio` itself is read differently. {report['file_cio']['note']}.", ""]
    return [*lines, *report["notes"], ""]


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# SWAT+ version comparison", "", "Static source evidence. **Neither version was run, so no effect on results "
             "is verified.**", ""]
    lines += _table(["", "old", "new"], [
        [label, *(_code(report[side].get(key) or "unknown") for side in ("old", "new"))] for label, key in (
            ("version", "source_version"), ("commit", "source_commit"), ("fingerprint", "source_fingerprint"),
            ("parser", "parser_commit"), ("index format", "index_format"))])
    basis = report["comparability"]
    lines += _table(["section", "status", "why"], [[name, item["status"].replace("_", " "), "; ".join(item["reasons"]) or "-"]
                                                  for name, item in basis["sections"].items()])
    lines += [f"- {note}" for note in basis["notes"]] + [""]
    if report["scope"]:
        lines += ["Narrowed to " + ", ".join(f"{key} {_code(value)}" for key, value in report["scope"].items()) + ".", ""]
    titles = {"inputs": ("Input files", _inputs), "writers": ("Assignments", _writers),
              "guards": ("Conditions and loops", _guards), "operators": ("Whole-record operators", _operators)}
    for name, (title, render) in titles.items():
        if name == "writers" and report.get("dataset") is not None:
            lines += ["## Dataset", "", *_dataset(report["dataset"])]
        if name in basis["sections"]:
            lines += [f"## {title}", "", *(render(report[name]) if report[name] is not None else ["**Not compared.**", ""])]
    return "\n".join([*lines, "## Limits", "", *(f"- {limit}" for limit in report["limits"])]) + "\n"


def _is_empty(report: dict[str, Any]) -> bool:
    """A filter that matched nothing, as opposed to one that found no change."""
    seen = 0
    if report.get("inputs"):
        seen += sum(report["inputs"]["summary"]["files"].values())
    for name, keys in (("writers", ("variables", "matched_same_line", "matched_moved")),
                       ("guards", ("calls_added_or_removed", "not_determined"))):
        if report.get(name):
            seen += sum(report[name]["summary"][key] for key in keys)
    if report.get("guards"):
        summary = report["guards"]["summary"]
        seen += sum(tally["total"] for how in summary["pairs"].values() for tally in how.values())
        seen += summary["unpaired"]["removed"] + summary["unpaired"]["added"]
    if report.get("operators"):
        summary = report["operators"]["summary"]
        seen += sum(summary["functions"].values()) + sum(summary["uses_matched"].values()) + sum(summary["uses"].values())
    return not seen


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="swatplus-compare", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--old", type=Path, help="the earlier version's facts (default: the bundled release)")
    parser.add_argument("--new", type=Path, required=True, help="the later version's facts, from swatplus-build")
    parser.add_argument("--expect-old", default="", metavar="COMMIT", help="fail unless --old was built from this commit")
    parser.add_argument("--expect-new", default="", metavar="COMMIT", help="fail unless --new was built from this commit")
    parser.add_argument("--section", action="append", choices=SECTIONS, help="only this section (repeatable)")
    parser.add_argument("--file", default="", help="inputs: only this input file")
    parser.add_argument("--variable", default="", help="writers and guards: only this variable and its components")
    parser.add_argument("--procedure", default="", help="writers, guards and operators: only this routine")
    parser.add_argument("--allow-parser-mismatch", action="store_true",
                        help="compare facts from different parsers; every section is then marked partial")
    parser.add_argument("--json", action="store_true", help="write the whole comparison as JSON")
    parser.add_argument("--out", type=Path, help="write here (default: standard output)")
    data = parser.add_argument_group("one dataset against both versions")
    data.add_argument("--dataset", type=Path, help="a TxtInOut directory; it is only read")
    data.add_argument("--dataselector", type=Path, metavar="MCP_SERVER_JS", help="DataSelector's dist/mcp-server.js")
    data.add_argument("--node", default="node", help="the Node.js to run it with (default: node on PATH)")
    data.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds to wait for each answer")
    data.add_argument("--old-source", type=Path, help="the old checkout, for DataSelector's decision-table check")
    data.add_argument("--new-source", type=Path, help="the new checkout, likewise")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    sections = args.section or list(SECTIONS)
    if (args.dataset is None) != (args.dataselector is None):
        parser.error("--dataset and --dataselector go together")
    if args.dataset is not None and ("inputs" not in sections or args.file):
        parser.error("--dataset needs the inputs section over every file")
    try:
        if args.old is not None:
            old, first = load_side(args.old, args.expect_old)
        else:
            with resources.as_file(resources.files("tamandua").joinpath(BUNDLED_FACTS)) as path:
                old, first = load_side(path, args.expect_old)
        new, second = load_side(args.new, args.expect_new)
    except (IndexError_, OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"error: {exc}\n")
    report = compare_indexes(old, new, sections=sections, file=args.file, variable=args.variable, procedure=args.procedure,
                             allow_parser_mismatch=args.allow_parser_mismatch)
    report["old"]["facts"], report["new"]["facts"] = first, second
    problems = [f"{name} not compared: {'; '.join(item['reasons'])}"
                for name, item in report["comparability"]["sections"].items() if item["status"] == NOT_COMPARED]
    if args.dataset is not None:
        try:
            if report["inputs"] is None:
                raise DatasetCheckError("the input files were not compared")
            with dataselector(args.dataselector, node=args.node, timeout=args.timeout) as check:
                report["dataset"] = compare_dataset(report, old, new, args.dataset, check,
                                                    old_source=args.old_source, new_source=args.new_source)
        except DatasetCheckError as exc:
            report["dataset"] = {"error": str(exc)}
            problems.append(f"dataset check not made: {exc}")
    if not problems and report["scope"] and _is_empty(report):
        problems.append("nothing in either version matches that selection")
    text = json.dumps(report, indent=1, ensure_ascii=False) + "\n" if args.json else render_markdown(report)
    if args.out is None:
        sys.stdout.reconfigure(encoding="utf-8") if hasattr(sys.stdout, "reconfigure") else None
        sys.stdout.write(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8", newline="\n")
        print(f"report   {args.out}")
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
