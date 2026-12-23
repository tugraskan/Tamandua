"""What two SWAT+ versions make of the same dataset, judged by DataSelector.

:mod:`tamandua.index.compare` says a column was added. Which files of a real
dataset that touches, and which rows, is DataSelector's to say: its
``check_inputs`` walks every data line against a ``swatplus-layouts`` file.
This asks it twice, once with each version's layouts, and joins the answers to
the source differences. No dataset file is opened here and no rule of
DataSelector's is repeated.

The join is the point. A changed column often leaves every line with enough
values of the right type, so both checks pass while a value now lands in
another variable. Such files are reported as ``silent``.

Nothing is run, and the dataset is only read. The two answers are refused
unless they are about the same bytes and the layouts that were asked for, and
nothing is asked at all unless the source comparison is about the same two
indexes: fingerprint, commit, parser and format, each known on both sides.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any, Callable

from tamandua.index.build import SourceIndex
from tamandua.index.compare import identity_problems
from tamandua.index.layouts import layouts_json
from tamandua.mcp.client import McpError, McpStdioClient

CHECK_VERSION = "dataselector-input-preflight/2"
DEFAULT_TIMEOUT = 120.0

#: Calls ``check_inputs`` with these arguments, returning its structured result.
Check = Callable[[dict[str, Any]], dict[str, Any]]


class DatasetCheckError(RuntimeError):
    """The two checks could not be made, or cannot be compared."""


def _ask(check: Check, dataset: Path, layouts: Path, index: SourceIndex, source: Path | None) -> dict[str, Any]:
    arguments = {"dataset": str(dataset), "layouts": str(layouts), "detail": "full"}
    if source is not None:
        arguments["source"] = str(source)
    result = check(arguments)
    if result.get("check_version") != CHECK_VERSION:
        raise DatasetCheckError(f"DataSelector answered with {result.get('check_version') or 'no check version'}; "
                                f"this reads {CHECK_VERSION}")
    if result.get("status") == "error":
        raise DatasetCheckError(f"DataSelector could not check the dataset: {(result.get('error') or {}).get('message')}")
    used = result.get("expectations") or {}
    if used.get("sha256") != hashlib.sha256(layouts.read_bytes()).hexdigest() or \
            (used.get("swatplus") or {}).get("commit") != index.provenance.source_commit:
        raise DatasetCheckError("DataSelector did not judge the dataset against the layouts it was given")
    if result.get("detail") != "full":
        raise DatasetCheckError("DataSelector left out part of its answer")
    return result


def _bytes(result: dict[str, Any]) -> dict[str, str | None]:
    found = {item["file"].lower(): (item.get("identity") or {}).get("sha256") for item in result["files"]}
    found["file.cio"] = ((result.get("dataset") or {}).get("file_cio") or {}).get("sha256")
    return found


def _verdict(result: dict[str, Any], name: str) -> dict[str, Any]:
    """One file in one version's answer, with every line DataSelector names."""
    item = next(row for row in result["files"] if row["file"].lower() == name)
    row = {key: item.get(key) for key in (
        "outcome", "reason", "read_at", "needed", "rows_checked", "rows_unjudged", "short_rows", "bad_value_rows")}
    short = [entry for entry in result["findings"] if entry["file"].lower() == name]
    if short:
        row["short_lines"] = [{key: entry.get(key) for key in ("line", "found", "needed", "missing_columns", "at_end")}
                              for entry in short]
        if len(short) < item["short_rows"]:
            row["short_lines_omitted"] = item["short_rows"] - len(short)
    issues = [entry for entry in result["issues"] if str(entry.get("file") or "").lower() == name]
    if issues:
        row["issues"] = issues
    return row


def _issue_key(item: dict[str, Any]) -> str:
    # The reader's line moves between versions without the issue changing.
    return json.dumps({key: value for key, value in item.items() if key not in ("read_at", "message")}, sort_keys=True)


def _places(change: dict[str, Any]) -> dict[str, Any]:
    if change["change"] == "repeated_column":
        return {"change": change["change"], "old": change["column"]["path"], "new": change["column"]["path"],
                "old_positions": change["old_positions"], "new_positions": change["new_positions"]}
    old, new = change.get("old") or {}, change.get("new") or {}
    return {"change": change["change"], "old": old.get("path"), "old_position": old.get("position"),
            "new": new.get("path"), "new_position": new.get("position")}


def _changes(row: dict[str, Any]) -> dict[str, Any]:
    """A changed file in a few words, from the source comparison."""
    kinds: list[str] = []
    positions = []
    for record in row.get("records", ()):
        kinds += [change["change"] for change in record["changes"]]
        if "first_changed_position" in record:
            positions.append({"record": record["new"]["role"], "old_at": record["old"]["at"], "new_at": record["new"]["at"],
                              "first_changed_position": record["first_changed_position"],
                              "columns_shifted": record["columns_shifted"],
                              # Per column: where it was and is. A repeated column has several places.
                              "values": [_places(change) for change in record["changes"] if change["change"] in (
                                  "added", "removed", "replaced", "reordered", "type", "repeated_column")],
                              # Per value of a data line: what it filled and what it fills now.
                              "now_fills": record["positions_changed"],
                              **({"position_note": record["position_note"]} if "position_note" in record else {})})
    kinds += ["lines_before_data"] * ("lines_before_data" in row)
    kinds += ["records_removed"] * bool(row.get("removed_records")) + ["records_added"] * bool(row.get("added_records"))
    return {"source_status": row["status"], "affects": row.get("affects") or [], "changes": sorted(set(kinds)),
            **({"positions": positions} if positions else {}), **({"notes": row["notes"]} if row.get("notes") else {})}


def _affected(row: dict[str, Any], old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """The rows a change to what is read touches: all of them, or all of a kind.

    A column change applies to every line its record reads, whether or not the
    line still parses, so the lines DataSelector counted are the affected rows.
    """
    counts = [side["rows_checked"] + side["rows_unjudged"] for side in (old, new) if side["outcome"] != "unchecked"]
    if not counts:
        reason = old["reason"] or new["reason"]
        return {"rows": None, "why": "the dataset does not have this file" if reason == "missing"
                else f"DataSelector did not count its rows ({reason})"}
    before = row.get("lines_before_data")
    return {"rows": max(counts), "which": "every data line", **(
        {"note": f"data starts after line {len(before['old'])} in the old version and {len(before['new'])} in the new, "
                 "so the line in between is a header to one and data to the other"} if before else {})}


def compare_dataset(report: dict[str, Any], old: SourceIndex, new: SourceIndex, dataset: Path, check: Check, *,
                    old_source: Path | None = None, new_source: Path | None = None) -> dict[str, Any]:
    """Check one dataset against both versions and say which files and rows differ.

    ``report`` is :func:`~tamandua.index.compare.compare_indexes`'s, for its
    ``inputs`` over every file. ``check`` calls DataSelector; see
    :func:`dataselector`. The sources are only for its decision-table check.

    ``old`` and ``new`` must be the indexes ``report`` compared; anything else
    is refused before DataSelector is asked.
    """
    problems = identity_problems(report, old, new)
    if problems:
        raise DatasetCheckError(f"the comparison and the indexes are not about the same versions: {'; '.join(problems)}")
    if not report.get("inputs") or report["scope"].get("file"):
        raise DatasetCheckError("the dataset check needs the inputs section over every file")
    dataset = dataset.resolve()
    answers = []
    with tempfile.TemporaryDirectory(prefix="swatplus-compare-") as folder:
        for name, index, source in (("old", old, old_source), ("new", new, new_source)):
            path = Path(folder) / f"{name}-layouts.json"
            path.write_text(json.dumps(layouts_json(index), indent=1, ensure_ascii=False) + "\n",
                            encoding="utf-8", newline="\n")
            answers.append(_ask(check, dataset, path, index, source))
    before, after = answers
    if _bytes(before) != _bytes(after):
        raise DatasetCheckError("the dataset changed between the two checks; run the comparison again")

    differences = {name: row for row in report["inputs"]["files"]
                   for name in {row["file"].lower(), row.get("old_file", row["file"]).lower()}}
    files, unaffected = [], []
    for item in before["files"]:
        name = item["file"].lower()
        left, right = _verdict(before, name), _verdict(after, name)
        change = differences.get(name)
        ours = {_issue_key(entry) for entry in left.get("issues", ())}
        theirs = {_issue_key(entry) for entry in right.get("issues", ())}
        same = ours == theirs and all(left[key] == right[key] for key in (
            "outcome", "reason", "short_rows", "bad_value_rows", "rows_unjudged"))
        reads = change is not None and "read" in (change.get("affects") or [])
        if same and (change is None or change["status"] == "documentation_only"):
            unaffected.append(item["file"])
            continue
        row = {"file": item["file"], "named_at": f"file.cio:{item['cio_line']}",
               "source": _changes(change) if change else {"source_status": "no difference found", "affects": [], "changes": []},
               "verdict_changed": not same, "old": left, "new": right}
        if reads:
            row["affected"] = _affected(change, left, right)
            row["silent"] = same and left["outcome"] == "match"
        if right["reason"] == "no_layout" and left["reason"] != "no_layout":
            row["not_determined"] = "the new version's columns for this file are not in its layouts, so its rows were " \
                                    "not checked against the new version"
        files.append(row)

    def missing_file(item: dict[str, Any]) -> bool:
        return item["old"]["reason"] == "missing"

    # Issues on something other than a named file, such as the checkout.
    names = {item["file"].lower() for item in before["files"]}
    other = [[entry for entry in answer["issues"] if str(entry.get("file") or "").lower() not in names] for answer in answers]
    keys = [{_issue_key(entry) for entry in entries} for entries in other]
    present = [item for item in files if not missing_file(item)]
    counted = [item["affected"]["rows"] for item in present if (item.get("affected") or {}).get("rows")]
    result: dict[str, Any] = {
        "tool": "DataSelector check_inputs", "check_version": CHECK_VERSION, "dataset": before["dataset"],
        "summary": {
            "named_files": len(before["files"]), "files_read_differently": sum("affected" in item for item in present),
            "rows_read_differently": sum(counted),
            "files_with_uncounted_rows": [item["file"] for item in present
                                          if "affected" in item and item["affected"]["rows"] is None],
            "silent": [item["file"] for item in present if item.get("silent")],
            "verdict_changed": [item["file"] for item in present if item["verdict_changed"]],
            "not_determined": [item["file"] for item in present if "not_determined" in item],
            "changed_but_missing": [item["file"] for item in files if missing_file(item)]},
        "old": {"status": before["status"], "summary": before["summary"], "checks": before["checks"]},
        "new": {"status": after["status"], "summary": after["summary"], "checks": after["checks"]},
        "files": files, "unaffected": unaffected,
        "notes": ["This is a check of the input files. Neither version was run, so what it means for results is "
                  "unverified."]}
    for name, mine, theirs in (("old_only_issues", 0, 1), ("new_only_issues", 1, 0)):
        rows = [entry for entry in other[mine] if _issue_key(entry) not in keys[theirs]]
        if rows:
            result[name] = rows
    if "file.cio" in differences:
        result["file_cio"] = {**_changes(differences["file.cio"]), "note": "check_inputs does not judge file.cio itself; "
                              "use DataSelector's check_dataset with each version's source"}
    return result


class dataselector:  # noqa: N801 -- used as `with dataselector(...) as check`
    """A running DataSelector MCP server, as a :data:`Check`.

    Started with no dataset or index, so it builds nothing. The command comes
    from whoever runs this program; no MCP tool here accepts one.
    """

    def __init__(self, server: Path, *, node: str = "node", timeout: float = DEFAULT_TIMEOUT):
        if not server.is_file():
            raise DatasetCheckError(f"no DataSelector server at {server}")
        self._client = McpStdioClient([node, str(server.resolve())], timeout=timeout)

    def __enter__(self) -> Check:
        try:
            self._client.start()
            tool = next((item for item in self._client.list_tools() if item.get("name") == "check_inputs"), None)
            accepted = ((tool or {}).get("inputSchema") or {}).get("properties") or {}
            if not {"dataset", "layouts", "detail"} <= accepted.keys():
                raise DatasetCheckError("this DataSelector has no check_inputs that takes `layouts` and `detail`; update it")
        except (McpError, OSError) as exc:
            self._client.close()
            raise DatasetCheckError(f"DataSelector did not start: {exc}")
        except DatasetCheckError:
            self._client.close()
            raise
        return self._check

    def __exit__(self, *exc_info: object) -> None:
        self._client.close()

    def _check(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            result = self._client.call_tool("check_inputs", arguments)
        except (McpError, OSError) as exc:
            raise DatasetCheckError(f"check_inputs failed: {exc}")
        if result.structured is None:
            raise DatasetCheckError(f"check_inputs returned no structured result: {result.text[:200]}")
        return result.structured
