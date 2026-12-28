"""Every integer option of a control record, audited in one pass.

:func:`switch_audit` lists the fields of ``bsn_cc`` and sorts them by evidence.
An integer is not assumed to be a switch: it needs coded options in its comment,
or a comparison with a whole number that names a code. The rest are listed as
unclassified or excluded, with the reason, and the totals add up.

:func:`switch_detail` takes one of them further: which values lead into each
branch, and which calls and assignments that branch holds.

Both read the evidence :mod:`switches` gathers for ``swatplus-verify switch``.
Differences are places to look. A missing comment is not an error in the model.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterable

from tamandua.index.build import Field, SourceIndex
from tamandua.index.names import _is_array
from tamandua.index.operators import _DERIVED
from tamandua.index.pinned import DEFAULT_LIMIT, PinnedSource, Unverifiable, paged, pin
from tamandua.index.switch_branches import (
    KINDS, Branch, Construct, _condition_of, _holds, constructs, describe, guarded, leaves, read_condition,
)
from tamandua.index.switches import REPORTED, UNCERTAIN, Evidence, _case, _pointers, collect

DEFAULT_RECORD = "bsn_cc"
INVENTORY_SECTIONS = ("switches", "unclassified", "excluded")
DETAIL_SECTIONS = ("options", "differences", "branches", "guarded", "tests", "assigned", "inputs", "other_uses",
                   "unknowns")
#: Citations and names shown per summary row; ``sites`` or ``omitted`` counts the rest.
SHOWN = 3

LIMITS = [
    "Static source only. It does not say what a dataset sets, or that any branch ran. Ask DataSelector and Investigator.",
    "Options are read from the comment on the declaration. No manual was read.",
    "A difference is a place to look, not an error. A value no test names may still work through an ELSE or a skipped IF.",
    "enters_when and possible_when assume control reaches the construct, and treat every other term as unknown.",
    "Guarded statements are those written inside the branch. What a RETURN, EXIT or STOP skips is flagged, not listed.",
    "Function calls inside an expression are not listed as calls. Copies of a switch are not followed; see other_uses.",
    "Only the record's own fields are listed, not those of a record inside it.",
]

# ------------------------------------------------------------------ comments

#: ``0 = off`` or ``0: off``, at the start of a line or after ``;`` ``,`` ``:`` ``(``.
_CODE = re.compile(r"(?:^\s*|[;:(]\s*|(?<!\d),\s*)([+-]?\d+)\s*(?:=(?!=)|:(?!\d))\s*(?=\S)")
#: ``= 0 Static``
_CODE_AFTER = re.compile(r"^\s*=\s*([+-]?\d+)\s+(?=\S)")
#: ``0 variable storage method``: a code only when the comment has several.
_CODE_BARE = re.compile(r"^\s*([+-]?\d+)\s+(?=[A-Za-z])")
_UNUSED = re.compile(r"\bnot\s+used\b|\bunused\b", re.IGNORECASE)


def options(pinned: PinnedSource, declared: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The coded options in a declaration's comment, and what was left unread.

    Wider than the ``documented`` of :func:`switches.switch_report`, which takes one
    option per line. ``0 = curve number; 1 = Green and Ampt`` is two.
    """
    file, _, first = declared["at"].rpartition(":")
    name = pinned.file(file)
    lines = (declared.get("description") or "").splitlines()
    if name is None or not first.isdigit():
        return [], []
    places: list[int | None] = []
    follow = int(first)
    for text in lines:  # The parser joined these lines; find each again, in order.
        wanted = " ".join(text.split())
        at = next((number for number, raw in enumerate(pinned.lines(name, follow, follow + 20), follow)
                   if wanted in " ".join(raw.split())), None)
        places.append(at)
        follow = at + 1 if at else follow

    marks = [[match for pattern in (_CODE, _CODE_AFTER) for match in pattern.finditer(text)] for text in lines]
    bare = {number: match for number, text in enumerate(lines)
            if not marks[number] and (match := _CODE_BARE.match(text))}
    unread = []
    if len({match.group(1) for match in bare.values()}) > 1:
        for number, match in bare.items():
            marks[number] = [match]
    else:
        unread = [{"gap": "comment", "at": f"{name}:{places[number] or first}", "part": lines[number],
                   "message": "Starts with a number that may or may not be an option."} for number in bare]
    rows = []
    for number, found in enumerate(marks):
        for match, following in zip(found, [*found[1:], None]):
            meaning, last = lines[number][match.end():following.start() if following else None], number
            if following is None and meaning.count("(") > meaning.count(")") and number + 1 < len(lines):
                # An open bracket carries on: `1 = C-FARM (reserved,` / `not implemented), 2 = ...`
                rest = lines[number + 1][:marks[number + 1][0].start() if marks[number + 1] else None]
                if ")" in rest:
                    meaning, last = f"{meaning} {rest}", number + 1
            begin, end = places[number], places[last]
            rows.append({"value": int(match.group(1)), "meaning": " ".join(meaning.split()).strip(" ;,"),
                         "at": f"{name}:{begin}" if begin else declared["at"],
                         "source_lines": pinned.lines(name, begin, end or begin) if begin else []})
    return rows, unread


# --------------------------------------------------------------- one switch

#: What a summary row keeps of a difference, beside its places.
_SUMMARISED = ("difference", "value", "coverage", "known_values_without_a_case", "values_no_literal_case_selects")


def _unresolved_values(branch: dict[str, Any]) -> list[str]:
    """The values of one ``case`` that are not whole numbers."""
    return [] if branch.get("default") else _case(branch["statement"])[1]


class _Audited:
    """One field with its evidence, and everything both reports derive from it."""

    def __init__(self, pinned: PinnedSource, path: str, evidence: Evidence):
        self.pinned, self.path, self.evidence = pinned, path, evidence
        self.options, unread = options(pinned, evidence.declared)
        self.constructs = constructs(pinned, evidence.observed, path)
        self.comparisons = list(self._comparisons())
        generic = ("configured_value", "executed_branch", "value", "branches")
        self.unknowns = [gap for gap in evidence.gaps if gap["gap"] not in generic] + unread + [
            gap for built in self.constructs for gap in built.gaps]
        if not self.options:
            self.unknowns.append({"gap": "documentation", "at": evidence.declared["at"], "message":
                                  "No coded options were found in the comment. It may be documented elsewhere."})
        self.codes = {row["value"] for row in self.options}
        self.differences = self._differences()

    def _comparisons(self) -> Iterable[dict[str, Any]]:
        for row in self.evidence.observed:
            if "branches" in row:
                for branch in row["branches"]:
                    for test in branch["tests"]:
                        yield {**test, "in": "case", "negated": False, "at": branch["at"]}
            elif text := _condition_of(row["statement"]):
                for leaf, negated in read_condition(text, row.get("local_path", self.path)).leaves():
                    if leaf.test:
                        yield {**leaf.test, "in": row["construct"], "negated": negated, "at": row["at"]}

    @property
    def named(self) -> list[dict[str, Any]]:
        """Comparisons that name one code. ``> 0`` names none."""
        return [row for row in self.comparisons if row["relation"] in ("==", "/=")]

    def _unresolved(self) -> list[str]:
        """Where the switch meets something other than a whole number, which may stand for any code."""
        places = []
        for row in self.evidence.observed:
            if cases := [branch["at"] for branch in row.get("branches", ()) if _unresolved_values(branch)]:
                places += cases
            elif any(gap["gap"] == "value" and gap["at"] == row["at"] for gap in self.evidence.gaps):
                places.append(row["at"])
        return list(dict.fromkeys(places))

    def _differences(self) -> list[dict[str, Any]]:
        evidence, rows, unresolved = self.evidence, [], self._unresolved()
        named = {row["value"] for row in self.named}
        meanings: dict[int, list[dict[str, Any]]] = {}
        for row in self.options:
            meanings.setdefault(row["value"], []).append(row)
        ranged = [row for row in self.comparisons if row["relation"] not in ("==", "/=")]
        for value, found in sorted(meanings.items()):
            if value not in named:
                near = [row["at"] for row in ranged if _holds(row, value) != row["negated"]]
                rows.append({"difference": "documented_not_named_in_a_test", "value": value, "at": [found[0]["at"]],
                             "message": "No test names this code. It takes whatever path the other tests leave it.",
                             **({"coverage": UNCERTAIN, "unresolved_at": unresolved, "message":
                                 "No whole number in a test is this code, but a test that was not resolved may name it."}
                                if unresolved else {}),
                             **({"in_range_at": near} if near else {})})
            if len(found) > 1:
                rows.append({"difference": "described_more_than_once", "value": value,
                             "meanings": [row["meaning"] for row in found], "at": [row["at"] for row in found],
                             "message": "Compare the descriptions; they may or may not agree."})
        if self.options:
            for value in sorted(named - self.codes):
                rows.append({"difference": "tested_not_documented", "value": value,
                             "at": [row["at"] for row in self.named if row["value"] == value],
                             "message": "Named in a test but not in the option list on the declaration."})
            default = evidence.default["value"]
            if default is not None and default not in self.codes:
                rows.append({"difference": "default_not_documented", "value": default, "at": [evidence.default["at"]],
                             "message": "The declared default is not in the option list."})
        used = [*evidence.observed, *evidence.others]
        if used and (said := _UNUSED.search(evidence.declared.get("description") or "")):
            rows.append({"difference": "said_unused_but_read", "at": [evidence.declared["at"], *(row["at"] for row in used)],
                         "message": f"The comment says '{said.group()}', but these statements read it."})
        for row in evidence.observed:
            if row.get("has_default") is False:
                tests = [test for branch in row["branches"] for test in branch["tests"]]
                without = sorted(value for value in named | self.codes if not any(_holds(test, value) for test in tests))
                found = {"difference": "select_without_default", "at": [row["at"]],
                         "message": "A value without a case here selects no branch.",
                         "known_values_without_a_case": without}
                if open_cases := [{"at": branch["at"], "part": part} for branch in row["branches"]
                                  for part in _unresolved_values(branch)]:
                    # A named constant may be any of these values, so none is known to lack a case.
                    found.update(coverage=UNCERTAIN, known_values_without_a_case=None,
                                 values_no_literal_case_selects=without, unresolved_cases=open_cases,
                                 message="A value without a case here selects no branch. Which values those are is not "
                                         "known: a case is not a whole number.")
                rows.append(found)
        return rows

    @property
    def kind(self) -> str:
        if self.options:
            return "documented_and_tested" if self.comparisons else "documented_only"
        return "tested_only" if self.named else ""

    @property
    def why_unclassified(self) -> str:
        if self.comparisons:
            return "only_ordering_tests"
        if self.evidence.observed or self.evidence.others:
            return "used_without_a_literal_test"
        if any(gap["gap"] == "binding" for gap in self.unknowns):
            return "uses_not_settled"
        return "no_direct_use_found"

    def summary(self) -> dict[str, Any]:
        evidence, grouped = self.evidence, {}
        for row in self.comparisons:
            key = {name: row[name] for name in ("in", "relation", "value", "from", "to") if name in row}
            if row["negated"]:
                key["negated"] = True
            grouped.setdefault(tuple(key.items()), []).append(row["at"])
        tests = [{**dict(key), "sites": len(at), "at": at[:SHOWN]} for key, at in sorted(
            grouped.items(), key=lambda item: (str(dict(item[0]).get("value", "")), str(item[0])))]
        codes: dict[int, dict[str, Any]] = {}
        for row in self.options:
            code = codes.setdefault(row["value"], {"value": row["value"], "meaning": [], "at": []})
            code["meaning"].append(row["meaning"])
            code["at"].append(row["at"])
        routines = sorted({row["procedure"] for row in evidence.observed}, key=str.casefold)
        return {
            "variable": self.path, "at": evidence.declared["at"],
            "default": {"value": evidence.default["value"], "initializer": evidence.default["initializer"],
                        "at": evidence.default["at"]},
            "documented": list(codes.values()), "tests": tests,
            "tested_in": {"routines": len(routines), "names": routines[:SHOWN]},
            "assigned": {"sites": len(evidence.assigned), "at": [row["at"] for row in evidence.assigned][:SHOWN]},
            "inputs": [{"file": row["file"], "at": row["at"]} for row in evidence.inputs[:SHOWN]],
            "differences": [{key: row[key] for key in _SUMMARISED if key in row}
                            | {"sites": len(row["at"]), "at": row["at"][:SHOWN]} for row in self.differences],
            "other_uses": len(evidence.others),
            "unknowns": dict(sorted(Counter(gap["gap"] for gap in self.unknowns).items()))}


def _branch_row(audited: _Audited, built: Construct, branch: Branch, rows: list[dict[str, Any]]) -> dict[str, Any]:
    pinned, scope = audited.pinned, built.scope
    item = next(item for item in scope.statements if (item.line, item.text) == (branch.line, branch.statement))
    around = pinned.evidence(scope, built.opening)
    counts = Counter(row["kind"] for row in rows)
    calls = list(dict.fromkeys(row["name"] for row in rows if row["kind"] == "call"))
    sets = list(dict.fromkeys(row["name"] for row in rows if row["kind"] == "assignment"))
    row: dict[str, Any] = {
        "at": f"{scope.file}:{branch.line}", "procedure": scope.proc.name, "construct_at": built.at, "kind": branch.kind,
        "source_lines": pinned.lines(scope.file, item.line, item.end_line),
        "enters_when": branch.enters, "possible_when": branch.possible}
    if meanings := [found["meaning"] for found in audited.options if found["value"] == branch.needs]:
        row["documented_as"] = {"value": branch.needs, "meaning": meanings}
    if branch.other_terms and branch.enters != branch.possible:  # Equal: the switch settles it alone.
        row["also_depends_on"] = branch.other_terms
    if branch.earlier:
        row["earlier_tests_false"] = [f"{prior.statement} (line {prior.line})" for prior in branch.earlier]
    if branch.action is not None and around.get("guards"):
        around["guards"] = around["guards"][:-1]  # A one-line IF is listed as its own innermost guard.
    row.update({key: around[key] for key in ("guards", "loops", "context") if around.get(key)})
    enclosing = pinned.index.context_at(scope.proc.name, built.opening.line)[1]
    again = [f"{scope.file}:{region.line}" for region in enclosing if region.line != built.opening.line and any(
        region.line in other.tested_at or any(region.line == known.line for known in other.branches)
        for other in audited.constructs if other.scope is scope)]
    if again:
        row["enclosed_by_tests_of_the_switch"] = again
    row["guards_statements"] = {kind: counts[kind] for kind in KINDS if counts[kind]}
    for name, found in (("calls", calls), ("assigns", sets)):
        if found:
            row[name] = found[:2 * SHOWN]
            if len(found) > 2 * SHOWN:
                row[f"{name}_omitted"] = len(found) - 2 * SHOWN
    if left := leaves(rows):
        row["can_skip_what_follows"] = left
    return row


# ------------------------------------------------------------------ reports

def _record(pinned: PinnedSource, record: str, module: str) -> tuple[str, list[Field], list[dict[str, Any]]]:
    """The module that declares the record, its fields in source order, and what may be missing."""
    index = pinned.index
    found = [item for item in index.module_variables_named(record) if not module or item.module.lower() == module]
    if len(found) != 1:
        raise Unverifiable("ambiguous_declaration" if found else "undeclared",
                           f"{len(found)} module declarations fit {record}." + (
                               " Specify the defining module." if found else ""),
                           candidates=[f"{item.module}:{item.line}" for item in found])
    owner = found[0].module.lower()
    binding = pinned.names.module_variable(owner, record)
    match = _DERIVED.match(binding.vartype or "")
    derived = index.derived_type(match.group(2)) if match else None
    if derived is None:
        raise Unverifiable("not_a_record", f"{record} is {binding.vartype or 'of unknown type'}, not a record in the facts.")
    if derived.fields:
        state, why = pinned.names.component(binding, [derived.fields[0].name.lower()])
        if state != "known":
            raise Unverifiable("unresolved_declaration", why)
    file, _, lines = derived.location.partition(":")
    name, first = pinned.file(file), re.match(r"\d*", lines).group()  # type: ignore[union-attr]
    unknowns = []
    if name and first and re.search(r"\bextends\s*\(", pinned.lines(name, int(first), int(first))[0], re.IGNORECASE):
        unknowns.append({"gap": "inherited_fields", "at": f"{name}:{first}",
                         "message": "This type extends another, whose fields are not listed."})
    order = lambda item: (int(item.location.rpartition(":")[2] or 0), item.name.lower())  # noqa: E731
    return owner, sorted(derived.fields, key=order), unknowns


def _excluded(item: Field) -> str:
    kind, attributes = (item.vartype or "").strip().lower(), (item.declaration or "").partition("::")[0].lower()
    if _DERIVED.match(kind):
        return "record"
    if not re.match(r"integer\b", kind):
        return "not_integer" if kind else "type_unknown"
    if _is_array(item.name, item.declaration) or "dimension" in kind:
        return "array"
    return "pointer" if re.search(r"\bpointer\b", attributes) else ""


def _prepare(index: SourceIndex, source: PinnedSource | Path | str | None) -> PinnedSource:
    pinned = PinnedSource.open(index, source)
    if not index.reads_indexed:
        raise Unverifiable("facts_without_reads", "These facts carry no reads; the RHS sidecar is missing.")
    return pinned


def _fold(record: str, module: str) -> tuple[str, str]:
    record, module = record.strip().lower(), module.strip().lower()
    for text, what in ((record, "record must be a module variable such as bsn_cc"),
                       (module or "x", "module must be a Fortran module name")):
        if not re.fullmatch(r"[a-z_]\w*", text):
            raise ValueError(what)
    return record, module


def _next(answer: dict[str, Any], command: Callable[..., str], base: list[str], limit: int) -> list[str]:
    """Commands for the rows a page left out."""
    return [command(*base, "--section", name, "--offset", str(count["next_offset"]), "--limit", str(limit))
            for name, count in answer["counts"].items() if "next_offset" in count]


def _plain(*words: str) -> str:
    return " ".join(["swatplus-verify", "audit", *words])


def switch_audit(index: SourceIndex, source: PinnedSource | Path | str | None, switches: Iterable[str] = (), *,
                 record: str = DEFAULT_RECORD, module: str = "", section: str = "", offset: int = 0,
                 limit: int = DEFAULT_LIMIT, command: Callable[..., str] = _plain) -> dict[str, Any]:
    """Every field of a control record, sorted by whether the source shows it to be a switch."""
    record, module = _fold(record, module)
    wanted = list(dict.fromkeys(_field(name, record) for name in switches))
    head: dict[str, Any] = {"record": record, **({"module": module} if module else {})}
    tail = {"pin": pin(index), "limits": LIMITS}
    paged({name: [] for name in INVENTORY_SECTIONS}, section, offset, limit)  # A bad request fails before any work.
    try:
        pinned = _prepare(index, source)
        owner, fields, unknowns = _record(pinned, record, module)
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, **problem.json(), **tail}
    known = {item.name.lower() for item in fields}
    if missing := [name for name in wanted if name not in known]:
        raise ValueError(f"{record} has no field {', '.join(missing)}")
    rows: dict[str, list[dict[str, Any]]] = {name: [] for name in INVENTORY_SECTIONS}
    totals: Counter[str] = Counter()
    chosen = [item for item in fields if not wanted or item.name.lower() in wanted]
    scoped = ["--record", record] * (record != DEFAULT_RECORD) + ["--module", module] * bool(module)
    for item in chosen:
        name = item.name.lower()
        path, reason = f"{record}%{name}", _excluded(item)
        about = {"variable": path, "at": item.location, "type": item.vartype}
        if reason:
            rows["excluded"].append({**about, "reason": reason})
            totals[f"excluded:{reason}"] += 1
            continue
        try:
            audited = _Audited(pinned, path, collect(pinned, path, owner))
        except Unverifiable as problem:
            rows["unclassified"].append({**about, "reason": "not_settled", "why": problem.json()})
            totals["unclassified:not_settled"] += 1
            continue
        found, kind = audited.summary(), audited.kind
        if kind:
            rows["switches"].append({"evidence": kind, **found, "next": command(name, "--detail", *scoped)})
        else:
            comment = audited.evidence.declared.get("description")
            rows["unclassified"].append({"reason": audited.why_unclassified, "comment": comment, **found})
        totals[f"switches:{kind}" if kind else f"unclassified:{audited.why_unclassified}"] += 1
    page = paged(rows, section, offset, limit)
    return {**head, "module": owner, "status": REPORTED,
            "totals": {"fields": len(fields), "selected": len(chosen),
                       "integers": sum(re.match(r"integer\b", (item.vartype or "").strip().lower()) is not None
                                       for item in chosen), **dict(sorted(totals.items()))},
            **({"unknowns": unknowns} if unknowns else {}), **page,
            "next": _next(page, command, [*wanted, *scoped], limit), **tail}


def _field(name: str, record: str) -> str:
    root, percent, field = name.strip().lower().partition("%")
    if percent and root != record:
        raise ValueError(f"{name} is not a field of {record}; name its record with --record")
    return field if percent else root


def switch_detail(index: SourceIndex, source: PinnedSource | Path | str | None, switch: str, *,
                  record: str = DEFAULT_RECORD, module: str = "", at: str = "", section: str = "", offset: int = 0,
                  limit: int = DEFAULT_LIMIT, command: Callable[..., str] = _plain) -> dict[str, Any]:
    """One switch: the values that lead into each branch, and the statements the branch holds.

    ``at`` keeps one construct or branch, by the ``file:line`` of its test.
    """
    record, module = _fold(record, module)
    name = _field(switch, record)
    path = f"{record}%{name}"
    head: dict[str, Any] = {"variable": path, **({"module": module} if module else {}), **({"only_at": at} if at else {})}
    tail = {"pin": pin(index), "limits": LIMITS}
    paged({name: [] for name in DETAIL_SECTIONS}, section, offset, limit)
    try:
        pinned = _prepare(index, source)
        owner, fields, _ = _record(pinned, record, module)
        item = next((item for item in fields if item.name.lower() == name), None)
        if item is None:
            raise ValueError(f"{record} has no field {name}")
        if reason := _excluded(item):
            raise ValueError(f"{path} is not a single integer ({reason}: {item.vartype})")
        audited = _Audited(pinned, path, collect(pinned, path, owner))
    except Unverifiable as problem:
        return {**head, "status": UNCERTAIN, **problem.json(), **tail}
    evidence, chosen = audited.evidence, audited.constructs
    tests, unknowns = evidence.observed, audited.unknowns
    keep: Callable[[Construct, Branch], bool] = lambda built, branch: True  # noqa: E731
    if at:
        file, _, line = at.rpartition(":")
        place = pinned.file(file), int(line) if line.isdigit() else 0
        whole = [built for built in chosen if built.scope.file == place[0]
                 and place[1] in {built.opening.line, *built.tested_at}]
        one = [built for built in chosen if built.scope.file == place[0]
               and any(branch.line == place[1] for branch in built.branches)]
        # The opening line of a construct means all of it; another branch's line means that branch.
        opened = [built for built in whole if built.opening.line == place[1]]
        chosen = opened or one or whole
        if not chosen:
            raise ValueError(f"{path} is not tested at {at}; see --section tests")
        if not opened and one:
            keep = lambda built, branch: branch.line == place[1]  # noqa: E731
        lines = {(built.scope.file, number) for built in chosen for number in built.tested_at}
        tests = [row for row in tests if (row["at"].rpartition(":")[0], int(row["at"].rpartition(":")[2])) in lines]
        unknowns = [gap for built in chosen for gap in built.gaps]
    branches, inside = [], []
    for built in chosen:
        for branch in built.branches:
            if keep(built, branch):
                found = guarded(pinned, built, branch)
                branches.append(_branch_row(audited, built, branch, found))
                inside += found
    sections = {"options": audited.options, "differences": audited.differences, "branches": branches, "guarded": inside,
                "tests": tests, "assigned": evidence.assigned, "inputs": evidence.inputs, "other_uses": evidence.others,
                "unknowns": unknowns}
    page = paged(sections, section, offset, limit)
    base = [name, "--detail", *["--record", record] * (record != DEFAULT_RECORD), *["--module", module] * bool(module)]
    follow = _next(page, command, [*base, *["--at", at] * bool(at)], limit)
    if not at and branches:
        follow.append(command(*base, "--section", "guarded", "--at", (page.get("branches") or branches)[0]["at"]))
    return {**head, "module": owner, "status": REPORTED, "evidence": audited.kind or audited.why_unclassified,
            "default": evidence.default, "totals": {
                "constructs": len(chosen), "branches": len(branches),
                "branches_the_switch_does_not_affect": sum(built.independent for built in chosen),
                "guarded": {kind: count for kind in KINDS if (count := sum(row["kind"] == kind for row in inside))}},
            **page, "next": follow,
            "pointers": {name: value if name != "investigator" else {
                key: item for key, item in value.items() if key != "watch"} for name, value in _pointers(
                    pinned, path, evidence.declared["at"], evidence.inputs, tests).items()}, **tail}


# ------------------------------------------------------------------ as text

def _sites(row: dict[str, Any]) -> str:
    more = row.get("sites", len(row["at"])) - len(row["at"][:SHOWN])
    return ", ".join(row["at"][:SHOWN]) + (f" and {more} more" if more > 0 else "")


def _shown_test(row: dict[str, Any]) -> str:
    text = describe([(row["from"], row["to"])])["text"] if row["relation"] == "range" else f"{row['relation']} {row['value']}"
    return f"{row['in']}: {'not ' if row.get('negated') else ''}{text}"


def _switch_text(row: dict[str, Any]) -> list[str]:
    out = [f"{row['variable']}  [{row.get('evidence') or row['reason']}]  {row['at']}",
           f"  default     {row['default']['value'] if row['default']['value'] is not None else 'not a literal'}"]
    out += [f"  option {code['value']:<4} {' | '.join(code['meaning'])}  ({', '.join(code['at'])})"
            for code in row["documented"]]
    out += [f"  test        {_shown_test(test)}  x{test['sites']}  ({_sites(test)})" for test in row["tests"]]
    if row["assigned"]["sites"]:
        out.append(f"  assigned    x{row['assigned']['sites']}  ({_sites(row['assigned'])})")
    out += [f"  input       {found['file']}  ({found['at']})" for found in row["inputs"]]
    out += [f"  difference  {_difference_text(found)}" for found in row["differences"]]
    if row["other_uses"]:
        out.append(f"  other uses  {row['other_uses']}")
    if row["unknowns"]:
        out.append("  unknown     " + ", ".join(f"{name} x{count}" for name, count in row["unknowns"].items()))
    return out + ([f"  next        {row['next']}"] if "next" in row else [])


def _difference_text(row: dict[str, Any]) -> str:
    value = f" {row['value']}" if "value" in row else ""
    without = row.get("known_values_without_a_case")
    note = f", no case for {', '.join(map(str, without))}" if without else ""
    if row.get("coverage") == UNCERTAIN:
        note = ", but a test that was not resolved may name it" if "value" in row else \
            ", values without a case uncertain: a case was not resolved"
    return f"{row['difference']}{value}{note}  ({_sites(row)})"


def _detail_text(answer: dict[str, Any]) -> list[str]:
    out = [f"{answer['variable']}  [{answer['evidence']}]  default {answer['default']['value']}  "
           f"({answer['default']['at']})"]
    for row in answer.get("options", ()):
        out.append(f"  option {row['value']}: {row['meaning']}  ({row['at']})")
    out += [f"  difference: {_difference_text(row)}" for row in answer.get("differences", ())]
    for row in answer.get("branches", ()):
        out += ["", f"{row['at']}  {row['procedure']}  {' '.join(row['source_lines'][0].split())}"]
        enough = row["enters_when"]["text"] if row["enters_when"]["ranges"] else "no value on its own"
        out.append(f"  enters when {enough}; possible when {row['possible_when']['text']}")
        if "documented_as" in row:
            out.append(f"  needs {row['documented_as']['value']}: {' | '.join(row['documented_as']['meaning'])}")
        for name, label in (("also_depends_on", "also depends on"), ("earlier_tests_false", "earlier tests false"),
                            ("guards", "inside"), ("loops", "in loop"), ("calls", "calls"), ("assigns", "assigns"),
                            ("can_skip_what_follows", "can skip what follows")):
            if row.get(name):
                more = f" and {row[f'{name}_omitted']} more" if f"{name}_omitted" in row else ""
                out.append(f"  {label}: {'; '.join(row[name])}{more}")
        out.append("  holds: " + (", ".join(f"{count} {kind}" for kind, count in row["guards_statements"].items())
                                  or "nothing"))
    if answer.get("guarded"):
        out += ["", "guarded statements"]
        for row in answer["guarded"]:
            within = "; ".join(f"{inner['statement']} (line {inner['at'].rpartition(':')[2]})"
                               for inner in row.get("within", ()))
            out.append(f"  {row['at']}  [branch {row['branch']}]  {row['statement']}" + (f"  <- {within}" if within else "")
                       + (f"  ({row['within_is']})" if "within_is" in row else ""))
    for name in ("tests", "assigned", "inputs", "other_uses"):
        if answer.get(name):
            out += ["", name, *(f"  {row['at']}  {row['statement']}" for row in answer[name])]
    if answer.get("unknowns"):
        out += ["", "unknown", *(f"  {row['gap']}  {row.get('at', '')}  {row['message']}" for row in answer["unknowns"])]
    return out


def as_text(answer: dict[str, Any]) -> str:
    """The same answer for reading. Every line that states a fact cites its place."""
    if answer["status"] != REPORTED:
        return f"{answer['status']}: {answer['reason']}: {answer['message']}\n"
    if "record" in answer:
        out = [f"{answer['record']} in {answer['module']}: " + ", ".join(
            f"{name} {count}" for name, count in answer["totals"].items())]
        for name in INVENTORY_SECTIONS:
            if answer.get(name):
                out += ["", name.upper()]
                for row in answer[name]:
                    out += _switch_text(row) if "default" in row else [f"{row['variable']}  [{row['reason']}]  "
                                                                       f"{row['type']}  {row['at']}"]
        out += [f"{gap['gap']}  {gap['at']}  {gap['message']}" for gap in answer.get("unknowns", ())]
    else:
        out = _detail_text(answer)
    out += ["", "Rows: " + ", ".join(f"{name} {count['shown']}/{count['total']}" for name, count in answer["counts"].items())]
    out += [f"next: {command}" for command in answer["next"]]
    made = answer["pin"]
    return "\n".join([*out, f"Source {made['source_commit']}, fingerprint {made['source_fingerprint']}.",
                      *(f"- {note}" for note in (*answer["limits"], *answer.get("guidance", ())))]) + "\n"
