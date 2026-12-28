"""Check one claim, "A calls B at this line", and check it again after a change.

:func:`check_call` reads the pinned line and answers ``supported``,
``contradicted`` or ``uncertain``. A supported claim comes with a citation: the
statement, its exact lines, their fingerprints and what stands around it.

:func:`recheck_call` looks for a citation in another revision and answers
``unchanged``, ``moved``, ``changed``, ``missing`` or ``uncertain``. A line
number is where to look, never what the statement is. When the same call stands
in several places and nothing tells them apart, the answer is ``uncertain``
with every candidate.

A spelling is not a target. Both checks first ask :mod:`tamandua.index.names`
what the name is in the caller. If an import renames another routine to it, or
it is an array there, the statement is shown but never counted as the call.

This checks one structured claim. It does not read prose, and a call written in
the source is not a call that ran.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tamandua.index.build import SourceIndex
from tamandua.index.compare import _Site, spelled
from tamandua.index.names import PROCEDURE, UNRESOLVED, Binding
from tamandua.index.pinned import PinnedSource, Scope, Unverifiable, digest, pin
from tamandua.index.reads import (
    _CALL, _CONSTRUCT_NAME, _IF, _LABEL, LogicalStatement, _closing, _skip_literal, _skip_space,
)

#: 2: the cited name was resolved to the routine it calls, kept as ``callee_owner``.
CITATION_FORMAT = "2"
SUPPORTED, CONTRADICTED, UNCERTAIN = "supported", "contradicted", "uncertain"
UNCHANGED, MOVED, CHANGED, MISSING = "unchanged", "moved", "changed", "missing"
MAX_CANDIDATES = 20

LIMITS = [
    "Source text only. A call that is written is not shown to run, or to run in any given configuration.",
    "Both the parser and the statement text must show the call; where they differ the answer is uncertain.",
    "The called name is resolved through imports, hosts and declarations. Where that is not settled the answer is "
    "uncertain; generic names and procedure pointers are not resolved.",
    "Statements are compared ignoring case, spacing and comments. `exact_lines_same` says whether the raw lines match.",
    "A citation's fingerprints show accidental edits. They do not prove who made it, or that its claim was ever true.",
    "The source commit is the checkout's HEAD; the source fingerprint covers uncommitted edits too.",
]

_NAME = re.compile(r"[A-Za-z_]\w*\Z")
_WORD = re.compile(r"\w+")
_AT = re.compile(r"([^:\n]+):(\d{1,9})\Z")
_NOT_EXECUTABLE = re.compile(
    r"(?:external|intrinsic|use|import|interface|procedure|end\s*\w*|format)\b(?!\s*=)", re.IGNORECASE)


# ----------------------------------------------------------------- the calls

@dataclass(frozen=True)
class Reference:
    """One call in a statement: how it is written, and its argument text."""

    form: str
    arguments: str


@dataclass(frozen=True)
class CallSite:
    callee: str
    scope: Scope
    statement: LogicalStatement
    references: tuple[Reference, ...]
    site: _Site
    before: str
    after: str

    @property
    def at(self) -> str:
        return f"{self.scope.file}:{self.statement.line}"

    @property
    def key(self) -> str:
        return self.site.key

    @property
    def anchor(self) -> tuple:
        return (self.site.surroundings, spelled(self.before), spelled(self.after))

    def json(self) -> dict[str, Any]:
        return {"at": self.at, "statement": self.statement.text}


def references(text: str, name: str) -> list[Reference]:
    """Every ``call name(...)`` or ``name(...)`` in one statement, outside literals."""
    text = _CONSTRUCT_NAME.sub("", _LABEL.sub("", text.strip()))
    if "::" in text or _NOT_EXECUTABLE.match(text):
        return []
    wanted = name.lower()
    found: list[Reference] = []
    action, guard = text, _IF.match(text)
    if guard and (close := _closing(text, guard.end() - 1)) is not None:
        action = text[close + 1:].strip()
    call = _CALL.match(action)
    if call and re.sub(r"\s+", "", call.group(1)).lower() == wanted:
        begin = _skip_space(action, call.end())
        close = _closing(action, begin) if action[begin:begin + 1] == "(" else None
        found.append(Reference("call", action[begin + 1:close] if close is not None else ""))
    position, previous = 0, ""
    while position < len(text):
        char = text[position]
        if char in "'\"":
            position, previous = _skip_literal(text, position), "'"
            continue
        word = _WORD.match(text, position)
        if word is None:
            previous = previous if char.isspace() else char
            position += 1
            continue
        begin = _skip_space(text, word.end())
        if word.group().lower() == wanted and previous not in ("%", "call") and text[begin:begin + 1] == "(":
            close = _closing(text, begin)
            if close is not None:
                found.append(Reference("function", text[begin + 1:close]))
        position, previous = word.end(), word.group().lower()
    return found


@dataclass(frozen=True)
class Calls:
    """The calls one procedure makes to another, and what could not be counted as one."""

    sites: list[CallSite]
    #: Lines where only one of the parser and the text shows a call.
    disputed: list[str]
    #: Statements that spell the name where it does not stand for the procedure.
    withheld: list[LogicalStatement]
    binding: Binding | None = None
    refusal: dict[str, Any] | None = None


def _refusal(scope: Scope, callee: Scope, binding: Binding) -> dict[str, Any] | None:
    """Why a name in ``scope`` is not ``callee``; ``None`` when it is."""
    place = f"{callee.file}:{callee.start}"
    if binding.kind == PROCEDURE and binding.at == place:
        return None
    reason = {PROCEDURE: "other_target", UNRESOLVED: "unresolved_name"}.get(
        binding.kind, "not_visible" if binding.at is None else "not_a_procedure")
    return {"reason": reason, "message": f"In {scope.proc.name}, `{callee.proc.name}` is not shown to be the procedure "
            f"at {place}: {binding.describe()}.", "bound_to": binding.json()}


def call_sites(source: PinnedSource, scope: Scope, callee: str) -> Calls:
    """The calls the parser and the text both show, where the name really is ``callee``."""
    proc = source.index.procedure(callee)
    binding = refusal = None
    if proc and proc.name.lower() != scope.proc.name.lower():
        binding = source.names.resolve(scope, callee)
        refusal = _refusal(scope, source.scope(callee), binding)
    indexed = {int(site.rpartition(":")[2]) for site in (proc.called_at if proc else ())
               if site.rpartition(":")[0].lower() == scope.proc.name.lower()}
    form = None if proc is None else "function" if proc.kind == "function" else "call"
    sites: list[CallSite] = []
    withheld: list[LogicalStatement] = []
    written = set()
    around = scope.statements
    for number, item in enumerate(around):
        if callee.lower() not in item.text.lower():
            continue
        found = tuple(ref for ref in references(item.text, callee) if form in (None, ref.form))
        if not found:
            continue
        written.add(item.line)
        if refusal:
            withheld.append(item)
        elif item.line in indexed:
            sites.append(CallSite(proc.name, scope, item, found, source.site(scope, item),
                                  around[number - 1].text if number else "",
                                  around[number + 1].text if number + 1 < len(around) else ""))
    disputed = [] if refusal else [f"{scope.file}:{line}" for line in sorted(indexed ^ written)]
    return Calls(sites, disputed, withheld, binding, refusal)


# ----------------------------------------------------------------- the claim

def _check_name(role: str, name: Any) -> str:
    if not isinstance(name, str) or not _NAME.match(name.strip()):
        raise ValueError(f"{role} must be a Fortran name")
    return name.strip()


def _identity(body: dict[str, Any]) -> str:
    return digest(json.dumps(body, sort_keys=True, ensure_ascii=False))


def _cite(source: PinnedSource, found: CallSite, calls: Calls) -> dict[str, Any]:
    sites = calls.sites
    scope, item = found.scope, found.statement
    lines = source.lines(scope.file, item.line, item.end_line)
    same = [site for site in sites if site.key == found.key]
    others = Counter(digest(site.key) for site in sites if site is not found)
    known = found.site.known
    body = {
        "citation_format": CITATION_FORMAT, "kind": "call", "caller": scope.proc.name, "callee": found.callee,
        "callee_owner": calls.binding.owner if calls.binding else None,
        "location": {"file": scope.file, "line": item.line, "end_line": item.end_line, "procedure_line": scope.start},
        "statement": item.text, "source_lines": lines,
        "fingerprints": {"lines": digest("\n".join(lines)), "statement": digest(found.key),
                         "procedure": digest("\n".join(source.lines(scope.file, scope.start, scope.end)))},
        "anchor": {
            "guards": list(found.site.guards) if known else None, "loops": list(found.site.loops) if known else None,
            "before": found.before, "after": found.after, "identical_statements": len(same),
            "distinguishable": sum(site.anchor == found.anchor for site in same) == 1,
            "other_calls": dict(sorted(others.items()))},
        "pin": pin(source.index),
    }
    return {**body, "citation_id": _identity(body)}


def _statement_at(scope: Scope, line: int) -> list[LogicalStatement]:
    return [item for item in scope.statements if item.line <= line <= item.end_line]


def _listed(sites: list[CallSite]) -> dict[str, Any]:
    return {"total": len(sites), "omitted": max(0, len(sites) - MAX_CANDIDATES),
            "sites": [site.json() for site in sites[:MAX_CANDIDATES]]}


def check_call(index: SourceIndex, source: PinnedSource | Path | str | None, caller: str, callee: str,
               at: str) -> dict[str, Any]:
    """Whether ``caller`` calls ``callee`` in the statement at ``at`` (``file.f90:line``)."""
    caller, callee = _check_name("caller", caller), _check_name("callee", callee)
    match = _AT.match(at.strip()) if isinstance(at, str) else None
    if match is None:
        raise ValueError("at must be file:line, e.g. hru_control.f90:297")
    claimed_file, line = match.group(1), int(match.group(2))
    report: dict[str, Any] = {"claim": {"kind": "call", "caller": caller, "callee": callee, "at": at.strip()}}

    def answer(status: str, reason: str, message: str, **evidence: Any) -> dict[str, Any]:
        return {**report, "status": status, "reason": reason, "message": message, **evidence,
                "pin": pin(index), "limits": LIMITS}

    try:
        pinned = PinnedSource.open(index, source)
        scope = pinned.scope(caller)
        if index.procedure(callee) is None:
            raise Unverifiable("callee_not_indexed", f"{callee} is not a procedure in the facts, so what the name "
                               "means here cannot be checked.", source_lines=[
                                   text for item in _statement_at(scope, line)
                                   for text in pinned.lines(scope.file, item.line, item.end_line)]
                               if pinned.file(claimed_file) == scope.file else [])
        pinned.scope(callee)
    except Unverifiable as problem:
        found = problem.json()
        return answer(UNCERTAIN, found.pop("reason"), found.pop("message"), **found)

    calls = call_sites(pinned, scope, callee)
    sites, disputed = calls.sites, calls.disputed
    if pinned.file(claimed_file) != scope.file:
        return answer(CONTRADICTED, "other_file", f"{scope.proc.name} is in {scope.file}, not at the cited file.",
                      calls_found=_listed(sites))
    here = [site for site in sites if site.statement.line <= line <= site.statement.end_line]
    if here:
        found = here[0]
        if pinned.conditional(scope.file, found.statement.line):
            return answer(UNCERTAIN, "conditional_compilation", "The call is between #if and #endif, so whether it is "
                          "compiled depends on the build.", evidence=pinned.evidence(scope, found.statement))
        return answer(
            SUPPORTED, "call_found", f"{scope.proc.name} calls {found.callee} in the statement at {found.at}.",
            evidence=pinned.evidence(scope, found.statement),
            calls_in_statement=sum(len(site.references) for site in here),
            other_calls=_listed([site for site in sites if site not in here]),
            citation=_cite(pinned, found, calls))
    refused = [item for item in calls.withheld if item.line <= line <= item.end_line]
    if refused:
        found = dict(calls.refusal)
        return answer(UNCERTAIN, found.pop("reason"), found.pop("message"),
                      evidence=[pinned.evidence(scope, item) for item in refused], **found)
    statements = _statement_at(scope, line)
    cited = [pinned.evidence(scope, item) for item in statements]
    if any(place == f"{scope.file}:{item.line}" for item in statements for place in disputed):
        return answer(UNCERTAIN, "parser_and_text_disagree", "Only one of the parser and the statement text shows a "
                      "call here.", evidence=cited)
    if scope.proc.name.lower() == callee.lower() and any(references(item.text, callee) for item in statements):
        return answer(UNCERTAIN, "recursive_call", "The facts do not keep calls a procedure makes to itself.",
                      evidence=cited)
    if any(_CALL.search(item.text) or "(" in item.text for item in statements) and (
            renamed := pinned.other_names(callee)):
        return answer(UNCERTAIN, "other_names", f"{callee} can be called by another name, which this check does not "
                      "resolve.", evidence=cited, other_names=renamed[:MAX_CANDIDATES])
    reason = ("not_this_call" if cited else "outside_procedure" if not scope.start <= line <= scope.end
              else "no_statement")
    return answer(CONTRADICTED, reason, {
        "not_this_call": f"The statement there does not call {callee}.",
        "outside_procedure": f"That line is outside {scope.proc.name} ({scope.file}:{scope.start}-{scope.end}).",
        "no_statement": f"There is no statement of {scope.proc.name} on that line; it may be blank or a comment.",
    }[reason], evidence=cited, calls_found=_listed(sites))


# --------------------------------------------------------------- the recheck

_SHAPE = {"citation_format": str, "kind": str, "caller": str, "callee": str, "location": dict, "statement": str,
          "source_lines": list, "fingerprints": dict, "anchor": dict, "pin": dict, "citation_id": str}


def _read_citation(citation: Any) -> dict[str, Any]:
    """The citation, or why it cannot be relied on."""
    def bad(message: str) -> Unverifiable:
        return Unverifiable("incomplete_citation", message)

    if not isinstance(citation, dict):
        raise bad("A citation is a JSON object, as `call` returns under `citation`.")
    for key, kind in _SHAPE.items():
        if not isinstance(citation.get(key), kind):
            raise bad(f"The citation has no usable `{key}`.")
    if citation["citation_format"] != CITATION_FORMAT or citation["kind"] != "call":
        raise bad("The citation is of a kind or format this version does not read.")
    body = {key: value for key, value in citation.items() if key != "citation_id"}
    if _identity(body) != citation["citation_id"]:
        raise Unverifiable("altered_citation", "The citation does not match its own fingerprint.")
    where, marks, anchor = citation["location"], citation["fingerprints"], citation["anchor"]
    if not (isinstance(where.get("file"), str) and all(
            type(where.get(key)) is int for key in ("line", "end_line", "procedure_line"))
            and "callee_owner" in citation and isinstance(citation["callee_owner"], (str, type(None)))
            and all(isinstance(line, str) for line in citation["source_lines"])
            and all(isinstance(marks.get(key), str) for key in ("lines", "statement", "procedure"))
            and all(isinstance(anchor.get(key), str) for key in ("before", "after"))
            and type(anchor.get("identical_statements")) is int and isinstance(anchor.get("other_calls"), dict)
            and all(type(count) is int for count in anchor["other_calls"].values())
            and all(anchor.get(key) is None or isinstance(anchor[key], list) for key in ("guards", "loops"))
            and _NAME.match(citation["caller"]) and _NAME.match(citation["callee"])):
        raise bad("The citation's location, fingerprints or anchor are incomplete.")
    if digest("\n".join(citation["source_lines"])) != marks["lines"] or digest(
            spelled(citation["statement"])) != marks["statement"]:
        raise Unverifiable("altered_citation", "The cited lines do not match their fingerprints.")
    return citation


def _elsewhere(pinned: PinnedSource, citation: dict[str, Any]) -> list[dict[str, str]]:
    """The cited statement written anywhere in the tree: where a renamed caller may be."""
    wanted = spelled(citation["statement"])
    return [{"at": f"{file}:{item.line}", "statement": item.text}
            for file, text in pinned._folded.items() if citation["callee"].casefold() in text
            for item in pinned.statements(file) if spelled(item.text) == wanted]


def _renamed_callee(scope: Scope, citation: dict[str, Any]) -> list[dict[str, str]]:
    """Statements in the caller that differ from the cited one only in the routine's name."""
    def without(text: str, name: str) -> str:
        return spelled(re.sub(rf"\b{re.escape(name)}\b", "?", text, flags=re.IGNORECASE))

    wanted = without(citation["statement"], citation["callee"])
    return [{"at": f"{scope.file}:{item.line}", "statement": item.text} for item in scope.statements
            if any(without(item.text, name) == wanted for name in set(_WORD.findall(item.text)))]


def recheck_call(citation: Any, index: SourceIndex, source: PinnedSource | Path | str | None) -> dict[str, Any]:
    """What became of a cited call in another revision, given its facts and source."""
    report: dict[str, Any] = {}

    def answer(status: str, reason: str, message: str, **evidence: Any) -> dict[str, Any]:
        holds = {UNCHANGED: True, MOVED: True, CHANGED: True, MISSING: False}.get(status)
        return {**report, "status": status, "reason": reason, "message": message, "claim_still_holds": holds,
                **evidence, "pin": pin(index), "limits": LIMITS}

    try:
        cited = _read_citation(citation)
        report["cited"] = {"caller": cited["caller"], "callee": cited["callee"], "statement": cited["statement"],
                           "at": f"{cited['location']['file']}:{cited['location']['line']}",
                           "citation_id": cited["citation_id"], "pin": cited["pin"]}
        pinned = PinnedSource.open(index, source)
    except Unverifiable as problem:
        found = problem.json()
        return answer(UNCERTAIN, found.pop("reason"), found.pop("message"), **found)

    def candidates(rows: list[dict[str, str]]) -> dict[str, Any]:
        return {"candidates": rows[:MAX_CANDIDATES], "candidates_omitted": max(0, len(rows) - MAX_CANDIDATES)}

    if index.procedure(cited["caller"]) is None and not pinned.definitions(cited["caller"]):
        rows = _elsewhere(pinned, cited)
        if rows:
            return answer(UNCERTAIN, "caller_missing", f"{cited['caller']} is gone, but the same statement stands "
                          "elsewhere. The source does not say one replaced the other.", **candidates(rows))
        return answer(MISSING, "caller_missing", f"{cited['caller']} is gone and the statement is nowhere in the tree.")
    try:
        scope = pinned.scope(cited["caller"])
        if index.procedure(cited["callee"]) is None and not pinned.definitions(cited["callee"]):
            written = [{"at": f"{scope.file}:{item.line}", "statement": item.text} for item in scope.statements
                       if references(item.text, cited["callee"])]
            rows = written or _renamed_callee(scope, cited)
            if rows:
                return answer(UNCERTAIN, "callee_missing", f"{cited['callee']} is no longer defined. These statements "
                              "still name it, or differ from the cited one only in the name.", **candidates(rows))
            return answer(MISSING, "callee_missing", f"{cited['callee']} is no longer defined, and nothing in "
                          f"{scope.proc.name} calls it.")
        pinned.scope(cited["callee"])
    except Unverifiable as problem:
        found = problem.json()
        return answer(UNCERTAIN, found.pop("reason"), found.pop("message"), **found)

    calls = call_sites(pinned, scope, cited["callee"])
    sites, disputed = calls.sites, calls.disputed
    if calls.withheld:
        # The spelling may be untouched while an import now gives it another meaning.
        found = dict(calls.refusal)
        rows = [{"at": f"{scope.file}:{item.line}", "statement": item.text} for item in calls.withheld]
        return answer(UNCERTAIN, found.pop("reason"), found.pop("message"), **found, **candidates(rows))
    if sites and calls.binding.owner != cited["callee_owner"]:
        def owned(owner: str | None) -> str:
            return f"the one in {owner}" if owner else "an external routine"
        return answer(UNCERTAIN, "other_target", f"`{cited['callee']}` was {owned(cited['callee_owner'])} and is now "
                      f"{owned(calls.binding.owner)}. The source does not say they are the same.",
                      bound_to=calls.binding.json(), **candidates([site.json() for site in sites]))

    def settled(status: str, found: CallSite, reason: str, message: str) -> dict[str, Any]:
        if pinned.conditional(scope.file, found.statement.line):
            return answer(UNCERTAIN, "conditional_compilation", "The call is between #if and #endif, so whether it is "
                          "compiled depends on the build.", evidence=pinned.evidence(scope, found.statement))
        old = cited["anchor"]
        lines = pinned.lines(scope.file, found.statement.line, found.statement.end_line)
        surroundings = "not_determined"
        if found.site.status == "available" and old["guards"] is not None:
            surroundings = "same" if (old["guards"], old["loops"]) == (
                list(found.site.guards), list(found.site.loops)) else "changed"
        return answer(status, reason, message, exact_lines_same=lines == cited["source_lines"],
                      surroundings=surroundings, old_source_lines=cited["source_lines"],
                      evidence=pinned.evidence(scope, found.statement), citation=_cite(pinned, found, calls))

    def placed(found: CallSite, reason: str) -> dict[str, Any]:
        here = (scope.file, found.statement.line) == (cited["location"]["file"], cited["location"]["line"])
        return settled(UNCHANGED if here else MOVED, found, reason,
                       "The same call is on the same line." if here else f"The same call is now at {found.at}.")

    key = cited["fingerprints"]["statement"]
    same = [site for site in sites if digest(site.key) == key]
    doubtful = {digest(spelled(item.text)) for item in scope.statements if f"{scope.file}:{item.line}" in disputed}
    if disputed and (not same or key in doubtful):
        # A doubtful line elsewhere cannot unmake a statement found whole. It
        # does matter once calls have to be counted.
        return answer(UNCERTAIN, "parser_and_text_disagree", "Only one of the parser and the statement text shows a "
                      "call on these lines, so the calls cannot be counted.", lines=disputed)
    if digest("\n".join(pinned.lines(scope.file, scope.start, scope.end))) == cited["fingerprints"]["procedure"]:
        # Not a line of the caller differs, so the call is where it was within it.
        line = scope.start + cited["location"]["line"] - cited["location"]["procedure_line"]
        for site in same:
            if site.statement.line == line:
                return placed(site, "procedure_unchanged")
    if len(same) == 1 and cited["anchor"]["identical_statements"] == 1:
        return placed(same[0], "only_identical_statement")
    if same:
        old = cited["anchor"]
        around = (None, None) if old["guards"] is None else (tuple(old["guards"]), tuple(old["loops"] or ()))
        wanted = (around, spelled(old["before"]), spelled(old["after"]))
        matches = [site for site in same if site.anchor == wanted]
        if len(matches) == 1 and old.get("distinguishable") is True:
            return placed(matches[0], "same_surroundings")
        return answer(UNCERTAIN, "repeated_statement", "The same call is written more than once, before or after, and "
                      "its surroundings do not single one out.", **candidates([site.json() for site in same]))

    kept = Counter(cited["anchor"]["other_calls"])
    left: list[CallSite] = []
    for site in sites:
        mark = digest(site.key)
        if kept[mark] > 0:
            kept[mark] -= 1
        else:
            left.append(site)
    gone = 1 + sum(count for count in kept.values() if count > 0)
    if len(left) == 1 and gone == 1:
        return settled(CHANGED, left[0], "only_unmatched_call", f"{scope.proc.name} still calls {cited['callee']}, but "
                       "the statement differs. It is the only call left unmatched on either side.")
    if left:
        return answer(UNCERTAIN, "several_unmatched_calls", "The cited statement is gone and more than one pairing "
                      "with the remaining calls is possible.", **candidates([site.json() for site in left]))
    renamed = pinned.other_names(cited["callee"])
    if renamed:
        return answer(UNCERTAIN, "other_names", f"The cited call is gone, but {cited['callee']} can be called by "
                      "another name, which this check does not resolve.", other_names=renamed[:MAX_CANDIDATES])
    return answer(MISSING, "call_removed", f"{scope.proc.name} no longer makes this call to {cited['callee']}.",
                  remaining_calls=_listed(sites))
