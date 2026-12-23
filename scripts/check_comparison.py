#!/usr/bin/env python
"""Recount a ``swatplus-compare --json`` report from the facts files themselves.

    python scripts/check_comparison.py --old old/swatplus-facts.json --new new/swatplus-facts.json --report full.json

Reads the two sidecars as plain JSON and shares no matching code with
``tamandua.index.compare``, so a statement or file that comparison lost shows
up here. Exits 1 when the counts do not reconcile.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path

from tamandua.index import load_snapshot
from tamandua.index.layouts import layouts_json


def statements(facts: Path) -> Counter:
    raw = json.loads((facts.parent / "swatplus-rhs.json").read_text(encoding="utf-8"))["assignments"]
    return Counter((path, item[0].lower(), re.sub(r"\s+", "", item[2]).lower()) for path, items in raw.items()
                   for item in {(entry["procedure"], entry["line"], entry["raw"]) for entry in items})


def columns(layout: dict) -> list[str]:
    return sorted(json.dumps([(item["name"], item["path"], re.sub(r"\s", "", item["vartype"] or "").lower(),
                               item.get("repeat")) for item in record["columns"]]) for record in layout["records"])


def surroundings(report: dict) -> list[str]:
    """Whether every pair is in exactly one class, and every changed one is listed once."""
    problems = []
    classes = ("same", "guards_changed", "loops_changed", "guards_and_loops_changed", "not_determined")
    summary, guards = report["writers"]["summary"], report["guards"]
    split = summary["matched_surroundings"]
    pairs = guards["summary"]["pairs"]
    for name, tally in [*split.items(), *pairs["assignment"].items(), *pairs["call"].items()]:
        if tally["total"] != sum(tally[key] for key in classes):
            problems.append(f"the surroundings of {name} do not add up")
    for name in ("same_line", "moved"):
        print(f"same text, {name.replace('_', ' ')}: " + ", ".join(f"{split[name][key]} {key}" for key in ("total", *classes)))
        if split[name]["total"] != summary[f"matched_{name}"]:
            problems.append(f"matched_{name} differs from its surroundings")

    def kind(item: dict) -> str:
        """Read off the listed evidence, not the report's own flags."""
        def plain(side: str, key: str) -> list[str]:
            return [re.sub(r"\s|\(line \d+\)$", "", text).lower() for text in item[side][key]]
        loops = [[re.sub(r"^do\w+=", "do=", text) for text in plain(side, "loops")] for side in ("old", "new")]
        relational = {".eq.": "==", ".ne.": "/=", ".lt.": "<", ".le.": "<=", ".gt.": ">", ".ge.": ">="}
        tests = [re.sub("|".join(map(re.escape, relational)), lambda found: relational[found.group(0)],
                        "\n".join(plain(side, "guards"))) for side in ("old", "new")]
        return {(True, False): "guards_changed", (False, True): "loops_changed", (True, True): "guards_and_loops_changed",
                (False, False): "same"}[tests[0] != tests[1], loops[0] != loops[1]]

    listed = Counter((item["of"], item["matched_by"], kind(item)) for item in guards["changes"])
    counted = Counter({(of, how, key): tally[key] for of, group in pairs.items() for how, tally in group.items()
                       for key in classes[1:4] if tally[key]})
    moved = Counter(item["old"]["at"] != item["new"]["at"] for item in guards["changes"]
                    if (item["of"], item["matched_by"]) == ("assignment", "same_text"))
    print(f"condition or loop changes listed: {sum(listed.values())}, of same-text assignments {moved[True]} moved and "
          f"{moved[False]} not")
    if listed != counted or any(sum(split[name][key] for key in classes[1:4]) != moved[flag]
                                for name, flag in (("moved", True), ("same_line", False))):
        problems.append("the listed condition changes are not the counted ones")

    def rows(items: list, of: str) -> Counter:
        return Counter((of, item["old"]["at"], item["new"]["at"]) for item in items
                       if item.get("guards_changed") or item.get("loops_changed"))

    for change, how in (("changed", "only_one_left"), ("relocated", "same_text_other_routine")):
        written = rows([item for row in report["writers"]["variables"] for item in row["changes"] if item["change"] == change], how)
        if written != rows([item for item in guards["changes"] if item["matched_by"] == how], how):
            problems.append(f"{change} assignments under other conditions are not all in the guards section")
        print(f"{change} assignments under other conditions or loops: {sum(written.values())}")
    return problems


def positions(report: dict, layouts: list[dict]) -> list[str]:
    """Recheck each changed record value by value against the exported layouts."""
    by_place = [{(record["at"], len(record["columns"])): [item["path"] for item in record["columns"]]
                 for layout in side.values() for record in layout["records"]} for side in layouts]
    wrong, checked = [], 0
    for row in report["inputs"]["files"]:
        for record in row.get("records", ()):
            old, new = (side.get((record[name]["at"], record[name]["columns"])) for side, name in zip(by_place, ("old", "new")))
            moves = [(item["old"]["position"], item["new"]["position"]) for item in record["changes"] if item["change"] == "reordered"]
            if any(a == b for a, b in moves):
                wrong.append(f"{row['file']}: a column is reordered to its own position")
            if old is None or new is None:
                continue
            checked += 1
            width = max(len(old), len(new))
            left, right = (side + [None] * (width - len(side)) for side in (old, new))
            differ = [k + 1 for k in range(width) if (left[k] or "").lower() != (right[k] or "").lower()]
            if not set(differ) >= {item["position"] for item in record.get("positions_changed", ())} or any(
                    (item["old"], item["new"]) != (left[item["position"] - 1], right[item["position"] - 1])
                    for item in record.get("positions_changed", ())) or len(differ) != len(record.get("positions_changed", ())):
                wrong.append(f"{row['file']}: changed positions differ from the layouts")
    print(f"changed records rechecked value by value: {checked}; wrong: {len(wrong)}")
    return wrong


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("old", "new", "report"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    report = json.loads(args.report.read_text(encoding="utf-8"))
    problems = []

    before, after = statements(args.old), statements(args.new)
    gone, came = sum((before - after).values()), sum((after - before).values())
    kinds = Counter(item["change"] for row in report["writers"]["variables"] for item in row["changes"])
    both = kinds["changed"] + kinds["relocated"]
    # `if (a) x = 1` that became `if (b) x = 1` differs as text; the report calls it a guard change.
    # A guard change on an ordinary statement leaves its own text alone, so it is not in either count.
    summary = report["writers"]["summary"]
    regrouped = summary["matched_moved"] + summary["matched_same_line"] - sum((before & after).values())
    print(f"assignments whose text is only in one version: {gone} old, {came} new")
    print(f"reported: {kinds['removed'] + both} old, {kinds['added'] + both} new; matched under another one-line IF: {regrouped}")
    if gone != kinds["removed"] + both + regrouped or came != kinds["added"] + both + regrouped or regrouped < 0:
        problems.append("assignment counts do not reconcile")

    layouts = [layouts_json(load_snapshot(path))["files"] for path in (args.old, args.new)]
    differ = {name for name in layouts[0].keys() | layouts[1].keys() if not name.startswith("unit_") and (
        name not in layouts[0] or name not in layouts[1] or columns(layouts[0][name]) != columns(layouts[1][name]))}
    named = {str(row.get(key, "")).lower() for row in report["inputs"]["files"] for key in ("file", "old_file")}
    print(f"files whose exported columns differ: {len(differ)}; not in the report: {sorted(differ - named) or 'none'}")
    if differ - named:
        problems.append("a changed layout is missing from the report")
    problems += surroundings(report) + positions(report, layouts)
    print("; ".join(problems) or "reconciled")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
