"""Try the verification pilots on every call and assignment of a real tree.

    python scripts/check_verification.py --facts old/swatplus-facts.json --source old/swatplus \\
        --new-facts new/swatplus-facts.json --new-source new/swatplus --out build/verification/sweep.json

For each call the facts hold: is the claim supported at its line, contradicted
one line outside the statement, and ``unchanged`` when its citation is checked
against the same tree? With a second tree, every citation is rechecked there and
the answers counted. Each is then checked again without the code under test: an
``unchanged`` or ``moved`` line must hold the cited text, and a ``missing``
statement must not stand anywhere in its caller's lines.

Then for every assignment: does the expression reader behind ``follow`` see the
same variables as the index's reads? And for every variable the index says a
routine reads: does the name resolver find a variable of that name there too?
Nothing is compiled or run.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from tamandua.index.claims import CONTRADICTED, MISSING, MOVED, SUPPORTED, UNCHANGED, check_call, recheck_call
from tamandua.index.follow import _updates, names_in, variables
from tamandua.index.layouts_cli import _load
from tamandua.index.names import ARGUMENT, LOCAL, MODULE_VARIABLE
from tamandua.index.pinned import PinnedSource, pin


def squeezed(lines: list[str]) -> str:
    """Code of some lines, without comments, spacing or case; naive about quotes on purpose."""
    return re.sub(r"[\s&]+", "", "".join(line.split("!")[0] for line in lines)).lower()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--facts", type=Path, default=None)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--new-facts", type=Path, default=None)
    parser.add_argument("--new-source", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    index = _load(args.facts)
    source = PinnedSource.open(index, args.source)
    newer = _load(args.new_facts) if args.new_source else None
    target = PinnedSource.open(newer, args.new_source) if newer else None

    claims, near, same, later, reasons = Counter(), Counter(), Counter(), Counter(), Counter()
    failures: list[dict] = []
    examples: dict[str, list] = defaultdict(list)
    for proc in index.procedures.values():
        for site in proc.called_at:
            caller, _, line = site.rpartition(":")
            file = index.procedure(caller).path
            found = check_call(index, source, caller, proc.name, f"{file}:{line}")
            claims[found["status"]] += 1
            if found["status"] != SUPPORTED:
                failures.append({"claim": found["claim"], "reason": found["reason"]})
                continue
            beyond = found["evidence"]["end_line"] + 1
            if not any(row["at"] == f"{file}:{beyond}" for row in found["other_calls"]["sites"]):
                other = check_call(index, source, caller, proc.name, f"{file}:{beyond}")
                near[other["status"]] += 1
                if other["status"] != CONTRADICTED:
                    examples["near " + other["status"]].append(other["claim"])
            again = recheck_call(found["citation"], index, source)
            same[again["status"]] += 1
            if again["status"] != UNCHANGED:
                failures.append({"claim": found["claim"], "self_recheck": again["reason"]})
            if target is None:
                continue
            then = recheck_call(found["citation"], newer, target)
            later[then["status"]] += 1
            reasons[f"{then['status']}: {then['reason']}"] += 1
            if len(examples[then["reason"]]) < 3:
                examples[then["reason"]].append({**found["claim"], "now": then.get("evidence", {}).get("at"),
                                                 "message": then["message"]})
            cited = squeezed(found["citation"]["source_lines"])
            if then["status"] in (UNCHANGED, MOVED):
                name, _, start = then["evidence"]["at"].rpartition(":")
                text = squeezed(target.lines(name, int(start), then["evidence"]["end_line"]))
                if text != cited:
                    failures.append({"claim": found["claim"], "text_differs_at": then["evidence"]["at"]})
            elif then["status"] == MISSING and newer.procedure(caller):
                scope = target.scope(caller)
                body = [squeezed([text]) for text in target.lines(scope.file, scope.start, scope.end)]
                if cited in body:
                    failures.append({"claim": found["claim"], "missing_but_written_in": scope.file})

    indexed: dict[tuple[str, int], set[str]] = defaultdict(set)
    for path, reads in index.reads.items():
        for read in reads:
            if read.kind in ("assignment", "copy", "function_argument"):
                indexed[read.procedure.lower(), read.line].add(path)
    operations, agree, differ = Counter(), 0, []
    for name in index.procedures:
        scope = source.scope(name)
        names = names_in(index, scope)
        seen: dict[int, set[str]] = defaultdict(set)
        for update in _updates(scope, names):
            operations[update.change.operation] += 1
            seen[update.item.line] |= variables(update.expression, names)
        for line, paths in seen.items():
            agree += len(paths & indexed[name, line])
            differ += [f"{scope.file}:{line} {path}" for path in paths ^ indexed[name, line]]

    roots: dict[tuple[str, str], set[str]] = defaultdict(set)
    for path, reads in index.reads.items():
        for read in reads:
            roots[read.procedure.lower(), path.split("%")[0]].add(path)
    kinds, components, not_variables, not_known = Counter(), Counter(), [], Counter()
    for (name, root), paths in sorted(roots.items()):
        binding = source.names.resolve(source.scope(name), root)
        kinds[binding.kind] += 1
        if binding.kind not in (MODULE_VARIABLE, LOCAL, ARGUMENT):
            not_variables.append(f"{name} {root}: {binding.describe()}")
            continue
        for path in paths:
            state, why = source.names.component(binding, path.split("%")[1:])
            components[state] += 1
            if state != "known":
                not_known[why] += 1

    report = {"pin": pin(index), "new_pin": pin(newer) if newer else None, "claims": claims,
              "claim_one_line_after_the_statement": near, "recheck_same_tree": same, "recheck_new_tree": later,
              "recheck_reasons": reasons, "failures": failures, "assignments": operations,
              "variables_read": {"agree": agree, "differ": differ},
              "names_read": {"resolved_as": kinds, "not_variables": not_variables, "components": components,
                             "components_not_known": not_known}, "examples": examples}
    text = json.dumps(report, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({key: value for key, value in report.items() if key != "examples"}, indent=1)[:6000])
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
