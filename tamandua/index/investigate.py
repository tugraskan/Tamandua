"""Route one source question to a few existing lookups and return a short, cited reply.

This is the opt-in ``investigate_source`` tool (``swatplus-mcp --investigate``).
It holds no index of its own. Three steps, all deterministic:

1. :func:`_plan` finds the names in a question that the index knows, and what
   is asked of them. A name with several meanings is returned as candidates,
   and a name the index lacks as not found. Neither is ever settled by a guess.
2. A gatherer per task (variable, procedure, file) collects every row the
   existing lookups hold, by section.
3. :func:`_render` groups neighbouring sites that share a routine and the same
   surrounding conditions, stops at a byte limit, and says what it left out and
   the call that returns it.

Everything reported is static. Conditions are quoted as source text and never
evaluated.
"""

from __future__ import annotations

import difflib
import json
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any, Iterable

from tamandua.index.analyze import MAX_PATHS
from tamandua.index.build import SourceIndex, _under, field_path
from tamandua.index.operator_effects import describe_use
from tamandua.index.trace import _site_context, variable_evidence

TASKS = ("variable", "procedure", "file")
VARIABLE_SECTIONS = ("declarations", "writes", "inputs", "uses", "outputs", "possible_record_writes",
                     "possible_record_outputs", "possible_copy_inputs")
PROCEDURE_SECTIONS = ("callers", "callees", "files", "paths", "arguments", "loops")
FILE_SECTIONS = ("opens", "reads", "writes", "positions")
SECTIONS = {"variable": VARIABLE_SECTIONS, "procedure": PROCEDURE_SECTIONS, "file": FILE_SECTIONS}
ALL_SECTIONS = tuple(dict.fromkeys(name for names in SECTIONS.values() for name in names))

MAX_BYTES = 8_000         # the whole reply, as the JSON text sent
MAX_QUESTION_CHARS = 500
MAX_ARGUMENT_CHARS = 256
MAX_TARGETS = 3           # investigated in one reply
MAX_CANDIDATES = 6        # listed for each ambiguous name
MAX_UNRESOLVED = 4
DEFAULT_LIMIT = 6         # sites per section
MAX_LIMIT = 20
_TEXT, _HEADER = 240, 120
_CONTEXT_DEPTH = 6

LIMITS = "Static source facts. Conditions are quoted, not evaluated; nothing here shows what a run did."


@dataclass
class Target:
    name: str
    task: str
    basis: str
    within: str = ""
    sections: tuple[str, ...] = ()


@dataclass
class Evidence:
    """Everything one target has, before any of it is cut to size."""

    head: dict[str, Any]
    sections: dict[str, list[dict]]
    wanted: tuple[str, ...]
    notes: list[str] = field(default_factory=list)
    unavailable: dict[str, str] = field(default_factory=dict)
    handoffs: list[dict] = field(default_factory=list)

    @property
    def answers(self) -> bool:
        """Whether a requested section has a row. In a limited scope a declaration alone is not one."""
        return any(self.sections.get(name) for name in self.wanted
                   if name != "declarations" or "within" not in self.head or self.wanted == ("declarations",))


class _Unresolved(Exception):
    def __init__(self, name: str, reason: str, message: str, **extra: Any):
        super().__init__(message)
        self.row = {"name": name[:80], "reason": reason, "message": message, **extra}


def _call(tool: str, **arguments: Any) -> dict:
    return {"tool": tool, "arguments": {key: value for key, value in arguments.items() if value not in ("", None)}}


def _cut(text: str, size: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= size else f"{text[:size]} ...(+{len(text) - size} chars)"


# ------------------------------------------------------------------ names

def _similar(name: str, known: Iterable[str]) -> dict:
    found = difflib.get_close_matches(name.lower(), sorted(set(known)), n=3, cutoff=0.8)
    return {"similar_spelling": found} if found else {}


def _variable_paths(index: SourceIndex) -> set[str]:
    return {*index.writers, *index.reads, *index._writer_paths().reads}


def _declarers(index: SourceIndex, root: str) -> dict[str, str]:
    """Routines that declare ``root`` themselves, as ``{lowercased name: name}``."""
    return {proc.name.lower(): proc.name for proc in index.procedures.values()
            if any(item.name.lower() == root for item in (*proc.arguments, *proc.locals))}


def _site_procedures(index: SourceIndex, path: str) -> Counter:
    """How many indexed sites a path has in each routine."""
    sites = {site.lower() for site in index.writers.get(path, ())}
    sites |= {item.site.lower() for item in index.reads.get(path, ())}
    sites |= {entry[1].lower() for entry in index._writer_paths().reads.get(path, ())}
    return Counter(site.rpartition(":")[0] for site in sites)


def _component_candidates(index: SourceIndex, name: str, within: str = "") -> list[dict]:
    rows = []
    for path in _variable_paths(index):
        if path.rpartition("%")[2] == name and "%" in path:
            places = _site_procedures(index, path)
            count = places[within.lower()] if within else sum(places.values())
            if count:
                rows.append({"target": path, "task": "variable", "sites": count,
                             **({"within": within} if within else {})})
    return sorted(rows, key=lambda row: (-row["sites"], row["target"]))


def _ambiguous(name: str, message: str, rows: list[dict]) -> _Unresolved:
    return _Unresolved(name, "ambiguous", message, candidate_count=len(rows), candidates=rows[:MAX_CANDIDATES])


# -------------------------------------------------------------- gatherers

def _merge_sites(rows: list[dict], path: str) -> list[dict]:
    """One row per source line, or per pair of lines when a value read there is copied later.

    A line that uses a value twice keeps both kinds. A read copied in two places is two
    rows, so both copies are counted and paged.
    """
    merged: dict[tuple[str, str], dict] = {}
    for row in rows:
        key = row["at"], row["via"]["at"] if "via" in row else ""
        site = merged.setdefault(key, {"at": row["at"], "procedure": row["procedure"], "line": row["line"]})
        text = row.get("statement") or row.get("expression")
        if text and text != "unavailable":
            site["text"] = text
        if row["target"] != path:
            site.setdefault("target", [])
            if row["target"] not in site["target"]:
                site["target"].append(row["target"])
        if "kind" in row:
            kind = f"{row['kind']}: {row['detail']}" if row.get("detail") else row["kind"]
            if kind not in site.setdefault("kind", []):
                site["kind"].append(kind)
        if row.get("file"):
            site["file"] = row["file"]
        if "via" in row:
            site["copied_at"] = row["via"]["at"]
        for item in row.get("operators", ()):
            effect = item.get("field_effect")
            site.setdefault("operators", []).append(
                item["operator"] + (f"; {effect['field']}: {effect['status']}" if effect else ""))
    return list(merged.values())


def _owner(row: dict) -> tuple[str, str]:
    first = row["via"][0] if "via" in row else row
    return ("module", first["module"]) if "module" in first else ("procedure", first["procedure"])


def _variable(index: SourceIndex, target: Target) -> Evidence:
    path = field_path(target.name)
    if path is None:
        raise _Unresolved(target.name, "unsupported", "Not a Fortran name or component path.")
    root = path.partition("%")[0]
    evidence = variable_evidence(index, path)
    declared = evidence["declarations"] = _module_files(index, evidence["declarations"])
    matched = [row for row in declared if "match" not in row]
    direct = [key for key in ("writes", "inputs", "uses", "outputs") if any(
        row["target"] == path for row in evidence[key])]
    notes: list[str] = []

    if not matched and not direct:
        if "%" not in path:
            raise _component_or_missing(index, path, target.within)
        if index.derived_type(root):
            raise _Unresolved(path, "unsupported", f"{root} is a derived type, not a variable. Ask about an instance.",
                              next=_call("describe_type", name=root))
        known = {key for key in _variable_paths(index) if key.startswith(f"{root}%")}
        raise _Unresolved(path, "not_found", f"{root} is indexed, but not this component." if declared or known
                          else "No declaration or site has this path.", **_similar(path, known or _variable_paths(index)))

    shadows = _declarers(index, root)
    within = target.within
    module = next((item.module for item in index.module_variables_named(root)
                   if item.module.lower() == within.lower()), "") if within else ""
    if within and not module:
        proc = index.procedure(within)
        if proc is None:
            raise _Unresolved(within, "not_found", "within must name an indexed procedure, or a module declaring this name.",
                              **_similar(within, index.procedures))
        within = proc.name
        own = [row for row in declared if _owner(row) == ("procedure", proc.name)]
        evidence["declarations"] = own or [row for row in matched if _owner(row)[0] == "module"]

        def keep(name: str) -> bool:
            return name.lower() == proc.name.lower()
    elif module:
        within = module
        evidence["declarations"] = [row for row in matched if _owner(row) == ("module", module)]

        def keep(name: str) -> bool:
            return name.lower() not in shadows
    else:
        # A routine that declares the name but has no site for this path adds no doubt.
        used = {row["procedure"].lower() for key, rows in evidence.items() if key != "declarations" for row in rows}
        owners = [row for row in matched if _owner(row)[0] == "module" or _owner(row)[1].lower() in used]
        owners = owners or matched
        if len(owners) > 1:
            places = _site_procedures(index, path)
            rows = []
            for row in owners:
                kind, name = _owner(row)
                rows.append({"target": path, "task": "variable", "within": name, "declared_at": row["at"],
                             **({"sites": places[name.lower()]} if kind == "procedure" else {})})
            rows.sort(key=lambda row: ("sites" in row, -row.get("sites", 0), row["within"].lower()))
            raise _ambiguous(path, "Several declarations share this name. Choose one with within.", rows)
        evidence["declarations"] = owners

        def keep(name: str) -> bool:
            return True

    if len({_owner(row) for row in evidence["declarations"]}) > 1 or (
            module and len(index.module_variables_named(root)) > 1):
        notes.append("Several modules declare this name. These facts do not say which one a site uses.")
    if not evidence["declarations"]:
        notes.append(f"No declaration that applies in {within} is indexed." if within
                     else "No declaration of this name is indexed.")

    sections: dict[str, list[dict]] = {}
    outside = 0
    for key in VARIABLE_SECTIONS:
        if key == "declarations":
            sections[key] = [_declaration(row) for row in evidence[key]]
            continue
        rows = _merge_sites(evidence[key], path)
        sections[key] = [row for row in rows if keep(row["procedure"])]
        outside += len(rows) - len(sections[key])
    head: dict[str, Any] = {"target": path}
    if within:
        head.update(within=within, rows_outside_within=outside)
    beneath = len({(site, key) for key in _under(sorted(index.writers), path) for site in index.writers[key]})
    read_beneath = len({(item.site, key) for key in _under(sorted(index.reads), path) for item in index.reads[key]})
    handoffs = []
    if beneath or read_beneath:
        head["component_sites"] = {"assigned": beneath, "read": read_beneath}
        handoffs.append(_call("writers" if beneath else "uses", variable=path))
    elif "%" not in path and (others := _component_candidates(index, path)):
        notes.append(f"{len(others)} other paths end in a component with this name, e.g. {others[0]['target']}.")

    unavailable = {}
    if not index.reads_indexed:
        reason = "These facts carry no reads. Rebuild with swatplus-build."
        unavailable = {"uses": reason, "outputs": reason, "possible_record_outputs": reason}
    if index.provenance.writers_missing:
        for key in ("writes", "possible_record_writes"):
            if not sections[key]:
                unavailable[key] = "Assignment coverage is incomplete. See coverage_note."
    wanted = target.sections or ("declarations", "writes", "inputs", "uses", "outputs")
    if "writes" in wanted and not sections["writes"] and sections["possible_record_writes"]:
        wanted = (*wanted, "possible_record_writes")
    return Evidence(head, sections, wanted, notes, unavailable, handoffs)


def _component_or_missing(index: SourceIndex, name: str, within: str) -> _Unresolved:
    if within and index.procedure(within) is None:
        within = ""
    rows = _component_candidates(index, name, within)
    if rows:
        return _ambiguous(name, "Not declared as a variable. It is a component of these paths.", rows)
    if within and (elsewhere := _component_candidates(index, name)):
        return _ambiguous(name, f"No path ending in this name has a site in {within}. These do elsewhere.", elsewhere)
    return _Unresolved(name, "not_found", "No indexed variable or component path has this name.",
                       **_similar(name, {part for path in _variable_paths(index) for part in path.split("%")}),
                       next=_call("search_fields", text=name))


def _module_files(index: SourceIndex, rows: list[dict]) -> list[dict]:
    """Cite the file of a module variable where the facts name exactly one for its module.

    The facts store ``module:line``. Other items of that module carry their file.
    """
    def cited(row: dict) -> dict:
        module = row.get("module")
        if not module:
            return row
        files = {item.location.partition(":")[0] for item in index.types.values()
                 if (item.module or "").lower() == module.lower()}
        files |= {proc.path for proc in index.procedures.values() if (proc.module or "").lower() == module.lower()}
        return {**row, "at": f"{files.pop()}:{row['at'].rpartition(':')[2]}"} if len(files) == 1 else row

    return [{**cited(row), **({"via": [cited(item) for item in row["via"]]} if "via" in row else {})} for row in rows]


def _declaration(row: dict) -> dict:
    names = {"at": "at", "target": "name", "declaration": "text", "units": "units", "description": "means",
             "initializer": "initial"}
    shown = {new: row[old] for old, new in names.items() if row.get(old)}
    if "match" in row:
        shown["match"] = row["match"]
    if "via" in row:
        shown["through"] = [f"{item['target']} ({item['at']}): {item.get('declaration') or item.get('type')}"
                            for item in row["via"]]
    return shown


def _procedure(index: SourceIndex, target: Target) -> Evidence:
    proc = index.procedure(target.name)
    if proc is None:
        raise _Unresolved(target.name, "not_found", "No indexed procedure has this name.",
                          **_similar(target.name, index.procedures))
    caller = None
    if target.within:
        caller = index.procedure(target.within)
        if caller is None:
            raise _Unresolved(target.within, "not_found", "within must name an indexed calling procedure.",
                              **_similar(target.within, index.procedures))
    notes, unavailable = [], {}

    def site(procedure: str, line: int, **extra: Any) -> dict:
        owner = index.procedure(procedure)
        text = index.read_statements.get(f"{owner.name if owner else procedure}:{line}")
        return {"at": f"{owner.path if owner else procedure}:{line}", "procedure": owner.name if owner else procedure,
                "line": line, **({"text": text} if text else {}), **extra}

    def ordered(rows: Iterable[dict]) -> list[dict]:
        return sorted(rows, key=lambda row: (row["at"].rpartition(":")[0], row["line"], row.get("calls", "")))

    callers = []
    for called in set(proc.called_at):
        name, _, line = called.rpartition(":")
        if line.isdigit():
            callers.append(site(name, int(line)))
    if proc.called_by and not callers:
        unavailable["callers"] = "These facts name callers without lines. Rebuild with swatplus-build."
        notes.append(f"Callers without lines: {_cut(', '.join(index.callers_of(proc.name)), _TEXT)}")
    callees = []
    for name in index.callees_of(proc.name):
        called = index.procedure(name)
        lines = {int(line) for owner, _, line in (item.rpartition(":") for item in (called.called_at if called else ()))
                 if owner.lower() == proc.name.lower() and line.isdigit()}
        callees += [site(proc.name, line, calls=name) for line in lines]
    if proc.callees and not callees:
        unavailable["callees"] = "These facts name callees without lines. Rebuild with swatplus-build."
        notes.append(f"Callees without lines: {_cut(', '.join(index.callees_of(proc.name)), _TEXT)}")
    if index.operators is None:
        notes.append("These facts do not index whole-record operators, which can also call functions.")
    else:
        callers += [site(use.procedure, use.line, kind=[f"operator ({use.operator})"])
                    for use in index.operators.uses_of(proc.name)]
        callees += [site(proc.name, use.line, calls=use.function, kind=[f"operator ({use.operator})"])
                    for use in index.operators.uses_in(proc.name) if use.resolved]
        doubtful = [use for use in (*index.operators.uses_in(proc.name), *index.operators.possible_uses_of(proc.name))
                    if not use.resolved]
        if doubtful:
            notes.append(f"{len(doubtful)} whole-record operator uses are unresolved, e.g. {doubtful[0].procedure}:"
                         f"{doubtful[0].line} {_cut(describe_use(index, doubtful[0]), _HEADER)}")

    paths = index.paths_to(proc.name)
    files = [{**_io_row(index, use), "file": use.file}
             for uses in index.io_by_file.values() for use in uses if use.procedure.lower() == proc.name.lower()]
    sections = {
        "callers": ordered(callers), "callees": ordered(callees), "files": ordered(files),
        "paths": [{"path": " -> ".join(path)} for path in paths],
        "arguments": [{"at": f"{proc.path}:{item.line}", "name": item.name, "text": item.declaration,
                       **({"units": item.units} if item.units else {}),
                       **({"means": item.description} if item.description else {})} for item in proc.arguments],
        "loops": [{"at": f"{proc.path}:{item.line}", "procedure": proc.name, "line": item.line, "text": item.header,
                   **({"end_line": item.end_line} if item.end_line else {})} for item in index.loops_in(proc.name)],
    }
    head: dict[str, Any] = {"target": proc.name, "at": proc.location, "kind": proc.kind or "unknown",
                            **({"module": proc.module} if proc.module else {})}
    wanted = target.sections or ("callers", "callees", "files")
    if caller is not None:
        # Only the two sections that describe a relationship between routines.
        inside = [row for row in sections["callers"] if row["procedure"].lower() == caller.name.lower()]
        through = [row for row, path in zip(sections["paths"], paths)
                   if caller.name.lower() in (name.lower() for name in path[:-1])]
        head.update(within=caller.name, rows_outside_within=len(sections["callers"]) - len(inside)
                    + len(paths) - len(through))
        sections = {"callers": inside, "paths": through}
        wanted = tuple(name for name in target.sections if name in sections) or ("callers", "paths")
        if not inside and "callers" not in unavailable:
            notes.append(f"No direct call from {caller.name} to {proc.name} is indexed.")
    if "paths" in wanted:
        notes.append(f"At most {MAX_PATHS} call paths are stored for a routine, so others can exist.")
    return Evidence(head, sections, wanted, notes, unavailable)


def _io_row(index: SourceIndex, use: Any) -> dict:
    proc = index.procedure(use.procedure)
    row = {"at": f"{proc.path if proc else use.procedure}:{use.line}", "procedure": use.procedure, "line": use.line,
           "op": use.op, **({"unit": use.unit} if use.unit else {})}
    text = index.read_statements.get(f"{use.procedure}:{use.line}")
    if text:
        row["text"] = text
    elif use.fields:
        row["fields"] = list(use.fields)
    if use.buffered:
        row["buffered"] = use.buffered
    return row


def _file(index: SourceIndex, target: Target) -> Evidence:
    name = target.name.strip().lower()
    uses = index.io_for_file(name)
    if not uses:
        raise _Unresolved(target.name, "not_found", "No indexed I/O statement resolves to this file. Some names are "
                          "built at run time and are indexed under the expression.", **_similar(name, index.io_by_file))
    within = ""
    kept = uses
    if target.within:
        proc = index.procedure(target.within)
        if proc is None:
            raise _Unresolved(target.within, "not_found", "within must name an indexed procedure.",
                              **_similar(target.within, index.procedures))
        within = proc.name
        kept = [use for use in uses if use.procedure.lower() == within.lower()]
    sections: dict[str, list[dict]] = {key: [] for key in FILE_SECTIONS}
    for use in kept:
        sections[{"open": "opens", "read": "reads", "write": "writes"}.get(use.op, "positions")].append(
            _io_row(index, use))
    for rows in sections.values():
        rows.sort(key=lambda row: (row["at"].rpartition(":")[0], row["line"], row["op"]))
    head: dict[str, Any] = {"target": uses[0].file}
    if within:
        head.update(within=within, rows_outside_within=len(uses) - len(kept))
    return Evidence(head, sections, target.sections or ("opens", "reads", "writes"))


_GATHER = {"variable": _variable, "procedure": _procedure, "file": _file}


# --------------------------------------------------------------- planning

_QUOTED = re.compile(r"[`'\"]")
_PATH = re.compile(r"[A-Za-z_]\w*(?:\s*\([^()?]*\))?(?:\s*%\s*[A-Za-z_]\w*(?:\s*\([^()?]*\))?)+")
_FILE = re.compile(r"(?<![\w.%])[\w\-]+(?:\.[\w\-]+)*\.[A-Za-z]\w*(?::(\d+))?")
_FORTRAN = re.compile(r"\.(?:f90|f95|f03|f08|f|for)(?:\.in)?$", re.IGNORECASE)
_UNIT = re.compile(r"\bunit\s*(?:number\s*)?=?\s*(\d+)\b", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z_]\w*")
_ROLES = {"subroutine": "procedure", "routine": "procedure", "procedure": "procedure", "function": "procedure",
          "variable": "variable", "field": "variable", "component": "variable", "array": "variable"}
_ROLE = "|".join(_ROLES)
_ABBREVIATIONS = {"e.g", "i.e", "etc", "vs"}
_RUN = re.compile(r"\b(?:at run ?time|(?:in|during) (?:my|the|a|this) (?:run|simulation)|my (?:run|dataset|output|results?)"
                  r"|actually (?:runs?|executes?|happens?)|how (?:many times|often))\b", re.IGNORECASE)
_CALLING = re.compile(r"\b(?:call(?:s|ed|er|ers|ee|ees|ing)?|invoke[sd]?|reach(?:es|ed)?)\b", re.IGNORECASE)

_CUES = {
    "variable": (
        ("writes", r"set|sets|assign\w*|writ\w+|modif\w+|chang\w+|updat\w+|comput\w+|calculat\w+|reset\w*|increment\w*"),
        ("inputs", r"inputs?|load\w*|read (?:in|from)"),
        ("uses", r"us(?:e|es|ed|age)|reads?|consum\w+|depend\w*|check\w*|test\w*|condition\w*|compar\w+|affect\w*"),
        ("outputs", r"outputs?|print\w*"),
        ("declarations", r"declar\w+|types?|units?|means?|meaning|defin\w+|default\w*"),
    ),
    "file": (("opens", r"open\w*"), ("reads", r"reads?|reading|load\w*|input|parse\w*"),
             ("writes", r"writ\w+|print\w*|output"), ("positions", r"clos\w+|rewind\w*|backspac\w+")),
    "procedure": (
        ("paths", r"paths?|reach\w*|chain|routes?"), ("files", r"files?|open\w*|reads?|writes?|i/?o|inputs?|outputs?"),
        ("arguments", r"arguments?|parameters?|signature|takes?"), ("loops", r"loops?|iterat\w+"),
    ),
}


_OBJECT = re.compile(r"\b(?:calls?(?:\s+to)?|calling|callers?\s+of|invok(?:es?|ing)|reach(?:es|ing)?)\s+(?:the\s+)?[`'\"]?$",
                     re.IGNORECASE)
_LEAD = rf"(?:\s+(?:the|{_ROLE}))*\s*[`'\"]?$"  # between a cue and the name it applies to
#: What can follow a name used as one. "surface?" and "surface routine" can be; "surface runoff" is not.
_NAME_ENDS = re.compile(rf"[`'\"]?(?:\s+(?:{_ROLE}))?\s*(?:$|[?.,;:)]|(?:and|or|to|from|by|in|inside|within|directly|ever|when"
                        r"|before|after|with|is|are|calls?|called|reach(?:es)?|invokes?|uses?|sets?|reads?|writes?)\b)", re.IGNORECASE)
_SCOPE = re.compile(rf"\b(?:from|in|inside|within|by){_LEAD}", re.IGNORECASE)
_PATH_END = re.compile(rf"\b(?:from|to|between|and){_LEAD}", re.IGNORECASE)
_PATH_WORD = re.compile(r"\b(?:paths?|chains?|routes?)\b", re.IGNORECASE)
_CALL_FOLLOWS = re.compile(rf"[`'\"]?\s+(?:(?:{_ROLE}|is|are|was|gets?|ever|also|directly|indirectly)\s+)*"
                           r"(?:calls?|called|invokes?|invoked|reach(?:es|ed)?)\b", re.IGNORECASE)
_KIND_OF = re.compile(r"\b(?:which|what|any|every|each|an?|another|no)\s+$", re.IGNORECASE)  # "which command calls"

#: Words that take the name after them out of the question.
_EXCLUDING = re.compile(
    r"(?:\b(?:outside|except(?:ing)?|exclud(?:e|es|ed|ing)|besides?|beyond|barring|ignor(?:e|ing)|omit(?:ting)?|without|minus"
    r"|(?:apart|aside)\s+from|in\s+addition\s+to|save\s+for|leav(?:e|ing)\s+out"
    r"|(?:other|else|elsewhere)(?:\s+\w+){0,3}?\s+than|(?:rather\s+than|instead\s+of)\s+(?:in|inside|within|by|from)"
    r"|not\s+(?:in|inside|within|by|from|counting|including)"
    r"|(?:all|any\w*|every\w*|no|nothing|nowhere|none)(?:\s+\w+)?\s+but)\b|\bnon-)"
    r"(?:\s+(?:of|for|in|inside|within|from|by|at|to|those|that|sites?|places?|uses?|used|calls?|calling|reads?|reading"
    rf"|writes?|writing|sets?|setting|where|when|it|is))*{_LEAD}|\bbut\s+not{_LEAD}", re.IGNORECASE)
_EXCLUDED_AFTER = re.compile(r"[`'\"]?\s+(?:is\s+)?(?:excluded|excepted|omitted|ignored|aside)\b", re.IGNORECASE)
_LISTED = re.compile(rf"[`'\"]?\s*(?:,|,?\s*(?:and|or|nor))(?:\s+(?:in|inside|within|by|from|not))*{_LEAD}", re.IGNORECASE)
#: "Where else", "what other routines": the routine named is where the asker has already looked.
_ELSEWHERE = re.compile(
    r"\b(?:elsewhere|(?:where|anywhere|somewhere|who|anyone|anything|something)\s+else|what\s+else\s+(?!do|is\b|are\b|in\b)"
    rf"|(?:an)?other\s+(?:{_ROLE}|place|site|caller|module|program)s?)\b", re.IGNORECASE)
#: Words a question is made of. SWAT+ also uses some of them as component names.
_ORDINARY = re.compile("|".join((
    *(words for cues in _CUES.values() for _, words in cues),
    "the|and|are|was|does|did|what|when|where|which|who|why|how|that|this|with|from|for|all|any|not|its|into|name"
    "|value|code|line|model|find|show|list|call|calls|called|callers|swat")), re.IGNORECASE)


def _cues(task: str, question: str, name: str) -> tuple[str, ...]:
    """The sections a question asks for, or none when it does not say."""
    found = [section for section, words in _CUES[task] if re.search(rf"\b(?:{words})\b", question, re.IGNORECASE)]
    if task == "procedure":
        item = rf"[`'\"]?{re.escape(name)}[`'\"]?"
        callees = re.search(rf"{item}\s+(?:(?:{_ROLE})\s+)?(?:calls?|invokes?)\b(?!\s+(?:sites?|paths?))|\bcallees?\b|\bit\s+calls?\b"
                            rf"|\bcalled\s+(?:by|from|in|inside)\s+(?:the\s+)?(?:(?:{_ROLE})\s+)?{item}",
                            question, re.IGNORECASE)
        callers = re.search(rf"\b(?:calls?|calling|invokes?)\s+(?:to\s+)?(?:the\s+)?(?:(?:{_ROLE})\s+)?{item}|\bcallers?\b"
                            rf"|{item}\s+(?:(?:is|are|gets?|being)\s+)*(?:called|invoked|used)\b"
                            rf"|\b(?:is|are)\s+(?:the\s+)?(?:(?:{_ROLE})\s+)?{item}.*\b(?:called|invoked|used)\b"
                            rf"|{item}\s+call\s+sites?", question, re.IGNORECASE)
        found = (["callers"] if callers else []) + (["callees"] if callees else []) + found
    elif task == "variable" and found and "declarations" not in found:
        found.insert(0, "declarations")
    return tuple(found)


def _holds(location: str, line: int) -> bool:
    span = re.search(r":(\d+)-(\d+)$", location)
    return bool(span) and int(span.group(1)) <= line <= int(span.group(2))


def _masked(text: str, match: re.Match) -> str:
    return text[:match.start()] + " " * (match.end() - match.start()) + text[match.end():]


def _names_a_routine(before: str, after: str, linking: bool) -> bool:
    """Whether an ordinary word that is also a procedure is used as its name here."""
    if _KIND_OF.search(before):
        return False
    if linking and _CALL_FOLLOWS.match(after):
        return True
    return bool(_NAME_ENDS.match(after)) and bool(
        _OBJECT.search(before) or _EXCLUDING.search(before)
        or (linking and (_SCOPE.search(before) or (_PATH_WORD.search(before) and _PATH_END.search(before)))))


def _excluded(question: str, names: list[tuple]) -> set[tuple[str, str]]:
    """The ``(name, task)`` pairs a question rules out, such as those in "outside a and b"."""
    out: set[tuple[str, str]] = set()
    previous = None
    for item in names:
        start, end, _, task, _ = item
        listed = previous is not None and previous[3] == task and _LISTED.fullmatch(question[previous[1]:start])
        if listed and not re.search(r"\b(?:and|or|nor)\b", listed.group(), re.IGNORECASE):
            # A bare comma can end the exclusion: "Outside a, b sets x".
            listed = re.match(r"[`'\"]?\s*(?:$|[?.,;]|(?:and|or)\b)", question[end:], re.IGNORECASE)
        if _EXCLUDING.search(question[:start]) or _EXCLUDED_AFTER.match(question[end:]) or listed:
            out.add(item[2:4])
            previous = item
        else:
            previous = None
    return out


@dataclass
class _Plan:
    targets: list[Target] = field(default_factory=list)
    unresolved: list[dict] = field(default_factory=list)
    handoffs: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _plan(index: SourceIndex, question: str) -> _Plan:
    plan = _Plan()
    names: list[tuple[int, int, str, str, str]] = []  # start, end, name, task, basis
    text = question
    for match in _PATH.finditer(text):
        names.append((*match.span(), field_path(match.group()) or match.group(), "variable", "component path in the question"))
    text = _PATH.sub(lambda match: " " * len(match.group()), text)

    for match in _FILE.finditer(text):
        name = match.group().partition(":")[0]
        if name.lower() in _ABBREVIATIONS:
            continue
        if _FORTRAN.search(name):
            inside = sorted((proc for proc in index.procedures.values()
                             if PurePosixPath(proc.path.replace("\\", "/")).name.lower() == name.lower()),
                            key=lambda proc: proc.name.lower())
            holding = [proc for proc in inside if match.group(1) and _holds(proc.location, int(match.group(1)))]
            if len(holding) == 1:
                plan.unresolved.append(_Unresolved(match.group(), "unsupported", "Source lines have their own lookup.", next=_call(
                    "context_at", procedure=holding[0].name, line=int(match.group(1)))).row)
            elif len(inside) == 1:
                names.append((*match.span(), inside[0].name, "procedure", f"only procedure in {name}"))
            elif inside:
                rows = [{"target": proc.name, "task": "procedure", "at": proc.location} for proc in inside]
                plan.unresolved.append(_ambiguous(name, "This source file holds several procedures.", rows).row)
            else:
                plan.unresolved.append(_Unresolved(name, "not_found", "No indexed procedure is in this source file.").row)
        else:
            names.append((*match.span(), name.lower(), "file", "file name in the question"))
        text = _masked(text, match)
    for match in _UNIT.finditer(text):
        plan.unresolved.append(_Unresolved(match.group(), "unsupported", "Unit numbers have their own lookup.",
                                           next=_call("unit_users", unit=match.group(1))).row)
        text = _masked(text, match)

    module_names = {name for _, name in index.module_variables}
    paths = _variable_paths(index)
    components = {path.rpartition("%")[2] for path in paths if "%" in path}
    roots = {path for path in paths if "%" not in path}
    maybe: list[dict] = []
    skipped: list[str] = []
    calling = bool(_CALLING.search(question))
    linking = calling or bool(_PATH_WORD.search(question))
    for match in _WORD.finditer(text):
        word = match.group().lower()
        start, end = match.span()
        before = re.search(rf"\b({_ROLE})\s+[`'\"]?$", text[:start], re.IGNORECASE)
        after = re.match(rf"[`'\"]?\s+({_ROLE})\b", text[end:], re.IGNORECASE)
        role = _ROLES[(before or after).group(1).lower()] if before or after else ""
        # "subroutine command" and "does command call" name a routine. "lateral flow variable" names nothing.
        named = word in index.procedures and (
            (before and role == "procedure") or _names_a_routine(question[:start], question[end:], linking))
        quoted = bool(_QUOTED.match(text[start - 1:start]) and _QUOTED.match(text[end:end + 1]))
        kinds = []
        if word in index.procedures:
            kinds.append("procedure")
        # A function's name is also typed where it is called; that is not a second meaning.
        if word in module_names or word in components or ("procedure" not in kinds and word in roots):
            kinds.append("variable")
        if word in index.types:
            kinds.append("type")
        marked = "_" in word or any(char.isdigit() for char in word) or quoted
        if word in _ROLES and not quoted:
            continue
        if not marked and not named:
            # An ordinary word that is also a name, such as `time` or `command`.
            if len(word) > 2 and not _ORDINARY.fullmatch(word):
                if word in index.procedures or word in module_names or word in components:
                    skipped.append(word)
                if word in index.procedures or word in module_names:
                    maybe.append({"target": word, "task": "procedure" if word in index.procedures else "variable"})
                if word in components:
                    maybe += _component_candidates(index, word)
            continue
        if named:
            kinds, basis = ["procedure"], "named as a procedure in the question"
        elif role and role in kinds:
            kinds, basis = [role], f"named as a {role} in the question"
        elif calling and "procedure" in kinds:
            kinds, basis = ["procedure"], "procedure name in a question about calls"
        else:
            basis = "name in the question"
        if not kinds:
            known = {*index.procedures, *module_names, *components, *roots}
            plan.unresolved.append(_Unresolved(word, "not_found", "No indexed procedure or variable has this name.",
                                               **_similar(word, known)).row)
        elif len(kinds) > 1:
            rows = [{"target": word, "task": kind} for kind in kinds if kind in TASKS]
            gap = _ambiguous(word, f"This name is a {' and a '.join(kinds)}.", rows).row
            plan.unresolved.append({**gap, "next": _call("describe_type", name=word)} if "type" in kinds else gap)
        elif kinds == ["type"]:
            plan.unresolved.append(_Unresolved(word, "unsupported", "Derived types have their own lookup.",
                                               next=_call("describe_type", name=word)).row)
        else:
            names.append((start, end, word, kinds[0], basis))

    names.sort()
    seen: set[tuple[str, str]] = set()
    excluded = _excluded(question, names)
    unique = [item for item in names if not (item[2:4] in seen or seen.add(item[2:4])) and item[2:4] not in excluded]
    procedures = [item for item in unique if item[3] == "procedure"]
    others = [item for item in unique if item[3] != "procedure"]
    relation = _relation(question, procedures) if len(unique) == 2 else None
    elsewhere = bool(_ELSEWHERE.search(question))
    limited = bool(others) and len(procedures) == 1 and not calling
    if relation:
        caller, called = relation
        plan.targets.append(Target(called, "procedure", "call relationship in the question", *(
            ("", ("callers",)) if elsewhere else (caller,))))
    elif limited and elsewhere:
        plan.targets += [Target(name, task, basis, "", _cues(task, question, name)) for _, _, name, task, basis in others]
    elif limited:
        scope = procedures[0][2]
        plan.targets += [Target(name, task, f"{basis}; limited to the one procedure named", scope,
                                _cues(task, question, name)) for _, _, name, task, basis in others]
    else:
        plan.targets += [Target(name, task, basis, "", _cues(task, question, name))
                         for _, _, name, task, basis in unique]
    if elsewhere and (relation or limited):
        plan.notes.append("The question also asks about other places, so sites are not limited to "
                          f"{relation[0] if relation else procedures[0][2]}.")
    for name, task in sorted(excluded):
        if limited and not elsewhere and task == "procedure":
            continue  # the sites are limited to another routine, which leaves this one out
        plan.unresolved.insert(0, _Unresolved(
            name, "unsupported", "Leaving a name out is not supported. Nothing was filtered, so the rows and counts can "
            "include it.").row)
    if re.search(r"\bcolumns?\b", question, re.IGNORECASE):
        plan.handoffs += [_call("output_column", file=name) for _, _, name, task, _ in unique
                          if task == "file" and any(use.op == "write" for use in index.io_for_file(name))]
    if not plan.targets and not plan.unresolved:
        rows = list({row["target"]: row for row in maybe}.values())
        if rows:
            plan.unresolved.append(_ambiguous(
                "question", "Only ordinary words match indexed names. Confirm one by passing it as target, "
                "or find a name from its meaning with search_fields.", rows).row)
        else:
            plan.unresolved.append(_Unresolved(
                "question", "unsupported", "No indexed variable, procedure or file is named. Give an exact name, or "
                "find one from its meaning with search_fields.").row)
    else:
        # In a question about calls, a routine passed over can be half of what was asked.
        looked_up = {name for _, _, name, _, _ in names}
        for word in dict.fromkeys(skipped) if linking else ():
            if word in index.procedures and word not in looked_up:
                plan.unresolved.append(_ambiguous(word, "Also an indexed procedure, but not clearly named as one here. "
                                                  "It was not looked up.", [{"target": word, "task": "procedure"}]).row)
        skipped = [word for word in skipped if word not in looked_up and not (linking and word in index.procedures)]
        if skipped:
            plan.notes.append("These words are also indexed names but were not looked up: "
                              f"{', '.join(list(dict.fromkeys(skipped))[:MAX_CANDIDATES])}.")
    if _RUN.search(question):
        plan.notes.append("Part of the question is about a run. These facts cannot answer that part.")
    return plan


def _relation(question: str, procedures: list[tuple]) -> tuple[str, str] | None:
    """``(caller, callee)`` when the words between two routines say which is which."""
    if len(procedures) != 2:
        return None
    first, second = procedures
    between = question[first[1]:second[0]].lower()
    if re.search(r"\b(?:called|reached|invoked)\b[^,;]*\b(?:by|from|in|inside)\b", between):
        return second[2], first[2]
    if re.search(r"\b(?:calls?|reach|reaches|invokes?)\b", between) and " and " not in between:
        return first[2], second[2]
    if re.search(r"\b(?:calls?|calling|callers?\s+of|invok(?:es?|ing)|reach(?:es)?)\b[^,;]*$", question[:first[0]], re.IGNORECASE) \
            and re.fullmatch(rf"\W*(?:\w+\s+){{0,3}}?(?:from|in|inside|within)(?:\s+(?:the|{_ROLE}))*\W*", between) \
            and not re.search(r"\b(?:and|or)\b", between):
        return second[2], first[2]
    if _PATH_WORD.search(question) and re.fullmatch(r"\W*to(?:\s+the)?\W*", between):
        return first[2], second[2]
    return None


# -------------------------------------------------------------- rendering

def _context(index: SourceIndex, row: dict) -> dict:
    found = _site_context(index, row["procedure"], row["line"])
    under = []
    for region in found.get("context", ()):
        if region["line"] == row["line"] and region["statement"] == row.get("text"):
            continue  # a logical IF: the site's own text already states the condition
        text = f"{_cut(region['statement'], _HEADER)} @{region['line']}"
        if prior := region.get("prior_tests_false"):
            shown = "; ".join(f"{_cut(test['statement'], _HEADER)} @{test['line']}" for test in prior[-2:])
            text += f" (only if false: {shown}{f'; +{len(prior) - 2} earlier' if len(prior) > 2 else ''})"
        under.append(text)
    if len(under) > _CONTEXT_DEPTH:
        under = [f"+{len(under) - _CONTEXT_DEPTH} outer levels omitted", *under[-_CONTEXT_DEPTH:]]
    return {**({"under": under} if under else {}),
            **({"context_status": found["context_status"]} if "context_status" in found else {})}


def _shown_row(row: dict) -> dict:
    shown = {}
    for key, value in row.items():
        if key in ("procedure", "line") or value is None:
            continue
        if isinstance(value, list):
            shown[key] = [_cut(item, _HEADER) for item in value[:4]]
            if len(value) > 4:
                shown[f"{key}_omitted"] = len(value) - 4
        else:
            shown[key] = _cut(value, _TEXT) if isinstance(value, str) and key != "at" else value
    return shown


def _groups(index: SourceIndex, rows: list[dict], contexts: dict, quoted: dict, section: str) -> list[dict]:
    """Rows as shown: neighbours in one routine under the same conditions share a header.

    A condition is quoted once for each routine. Later groups repeat only its ``@line``.
    """
    groups: list[dict] = []
    previous = None
    for row in rows:
        shown = _shown_row(row)
        if "procedure" not in row:
            groups.append(shown)
            continue
        at = row["at"]
        key = at, row.get("text")
        if key not in contexts:
            contexts[key] = _context(index, row)
        if "text" in shown:
            if at in quoted and quoted[at] != section:
                del shown["text"]
                shown["text_in"] = quoted[at]
            else:
                quoted[at] = section
        header = {"in": row["procedure"], **contexts[key]}
        if header == previous:
            groups[-1]["sites"].append(shown)
            continue
        previous = header
        under = []
        for text in header.get("under", ()):
            seen = (row["procedure"], text)
            line = re.search(r" @(\d+)(?: \(only if false: .*\))?$", text, re.DOTALL)
            under.append(f"@{line.group(1)}" if seen in quoted and line else text)
            quoted[seen] = section
        groups.append({**header, **({"under": under} if under else {}), "sites": [shown]})
    return groups


def _size(payload: Any) -> int:
    return len(json.dumps(payload, separators=(",", ":")))


def _warnings(index: SourceIndex, procedures: set[str]) -> dict | None:
    rows = {(item.file, item.line, item.code): f"{item.file}:{item.line} {item.code}: {_cut(item.message, _HEADER)}"
            for name in sorted(procedures) for item in index.warnings_for_procedure(name)}
    return {"count": len(rows), "first": list(rows.values())[:2]} if rows else None


class _Reply:
    """The payload, rebuilt from how many rows of each section are shown so far."""

    def __init__(self, index: SourceIndex, found: list[tuple[Target, Evidence]], plan: _Plan, offset: int, paging: bool):
        self.index, self.found, self.plan, self.offset, self.paging = index, found, plan, offset, paging
        self.shown: dict[tuple[int, str], int] = {}
        self.contexts: dict[tuple, dict] = {}
        self.not_covered: list[dict] = []

    def rows(self, position: int, section: str) -> list[dict]:
        rows = self.found[position][1].sections.get(section, [])
        return rows[self.offset:self.offset + self.shown.get((position, section), 0)]

    def result(self, position: int) -> dict:
        target, evidence = self.found[position]
        base = {"target": evidence.head["target"], "task": target.task, "within": evidence.head.get("within", "")}
        out: dict[str, Any] = {**evidence.head, "task": target.task, "matched_by": target.basis}
        counts, more, empty, body = {}, [], [], {}
        quoted: dict[Any, str] = {}
        for section, rows in evidence.sections.items():
            if section in evidence.unavailable:
                continue
            asked = section in evidence.wanted
            if self.paging and not asked:
                continue
            page = self.rows(position, section)
            if not rows:
                empty.append(section)
                continue
            counts[section] = {"total": len(rows), "shown": len(page)}
            after = self.offset + len(page)
            if after < len(rows):
                counts[section]["next_offset"] = after
                if asked:
                    more.append(_call("investigate_source", **base, section=section, offset=after))
        for section in evidence.wanted:
            if page := self.rows(position, section):
                body[section] = _groups(self.index, page, self.contexts, quoted, section)
        out["counts"] = counts
        if empty:
            out["none_indexed"] = empty
        if evidence.unavailable:
            out["unavailable"] = evidence.unavailable
        out["evidence"] = body
        if evidence.notes and not self.paging:
            out["notes"] = evidence.notes
        if not self.paging:
            more += evidence.handoffs
        if more:
            out["next"] = more
        return out

    def payload(self) -> dict:
        results = [self.result(position) for position in range(len(self.found))]
        reasons = {row["reason"] for row in self.plan.unresolved}
        # Ordinary evidence notes disappear on section pages. Keep this warning
        # in the reply itself, including when the missing write hid the target.
        missing = self.index.provenance.writers_missing if any(
            target.task == "variable" for target in self.plan.targets) else None
        if results:
            status = ("partial" if reasons or self.not_covered or missing
                      else "found" if any(evidence.answers for _, evidence in self.found) else "no_evidence")
        else:
            status = next(name for name in ("ambiguous", "not_found", "unsupported") if name in reasons)
        prov = self.index.provenance
        out: dict[str, Any] = {"status": status, "source": {
            "commit": (prov.source_commit or "unknown")[:12], "fingerprint": prov.source_fingerprint[:12],
            "compile_status": prov.compile_status}}
        if missing:
            out["coverage_note"] = f"These facts omit {missing}. Rebuild with swatplus-build."
        if results:
            out["results"] = results
        if self.plan.unresolved:
            out["unresolved"] = self.plan.unresolved[:MAX_UNRESOLVED]
            if len(self.plan.unresolved) > MAX_UNRESOLVED:
                out["unresolved_omitted"] = len(self.plan.unresolved) - MAX_UNRESOLVED
        if self.not_covered:
            out["not_covered"] = self.not_covered[:MAX_CANDIDATES]
            out["not_covered_count"] = len(self.not_covered)
        if self.plan.handoffs:
            out["next"] = self.plan.handoffs[:MAX_TARGETS]
        if self.plan.notes:
            out["notes"] = self.plan.notes
        names = {row["procedure"] for (position, section) in self.shown for row in self.rows(position, section)
                 if "procedure" in row}
        names |= {evidence.head["target"] for target, evidence in self.found if target.task == "procedure"}
        if warnings := _warnings(self.index, names):
            out["scanner_warnings"] = warnings
        out["limits"] = LIMITS
        return out

    def leave_out(self, position: int) -> None:
        target, _ = self.found.pop(position)
        self.not_covered.append(_call("investigate_source", target=target.name, task=target.task, within=target.within))


def _render(reply: _Reply, limit: int) -> dict:
    """Add one row at a time, a section each in turn, while the reply stays within its limit."""
    while len(reply.found) > MAX_TARGETS or (len(reply.found) > 1 and _size(reply.payload()) > MAX_BYTES * 3 // 4):
        reply.leave_out(len(reply.found) - 1)
    open_sections = [(position, section) for position, (_, evidence) in enumerate(reply.found)
                     for section in evidence.wanted if section not in evidence.unavailable]
    # Every target gets its first section before any gets its second.
    order = {key: [item for item in open_sections if item[0] == key[0]].index(key) for key in open_sections}
    open_sections.sort(key=lambda key: (order[key], key[0]))
    for _ in range(limit):
        for key in list(open_sections):
            position, section = key
            taken = reply.shown.get(key, 0)
            if reply.offset + taken >= len(reply.found[position][1].sections.get(section, ())):
                open_sections.remove(key)
                continue
            reply.shown[key] = taken + 1
            if _size(reply.payload()) > MAX_BYTES:
                reply.shown[key] = taken
                open_sections.remove(key)
    return reply.payload()


# ------------------------------------------------------------- the lookup

def _text(name: str, value: Any, size: int) -> str:
    if not isinstance(value, str) or len(value) > size:
        raise ValueError(f"{name} must be a string of at most {size} characters")
    return value.strip()


def investigate_source(index: SourceIndex, question: str = "", target: str = "", task: str = "", within: str = "",
                       section: str = "", offset: int = 0, limit: int = DEFAULT_LIMIT) -> dict:
    """Answer a question, or look up one exact target, within fixed work and size limits."""
    question = _text("question", question, MAX_QUESTION_CHARS)
    target, task, within, section = (_text(name, value, MAX_ARGUMENT_CHARS) for name, value in (
        ("target", target), ("task", task), ("within", within), ("section", section)))
    if bool(question) == bool(target):
        raise ValueError("give either question or target")
    if question and (task or within or section or offset):
        raise ValueError("task, within, section and offset need target instead of question")
    if task and task not in TASKS:
        raise ValueError(f"task must be one of {', '.join(TASKS)}")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    if type(offset) is not int or offset < 0 or (offset and not section):
        raise ValueError("offset must be a nonnegative integer and needs a section when nonzero")
    if section and not task:
        raise ValueError("section needs a task")
    if section and section not in SECTIONS[task]:
        raise ValueError(f"section for a {task} must be one of {', '.join(SECTIONS[task])}")
    if section and task == "procedure" and within and section not in ("callers", "paths"):
        raise ValueError("within limits only the callers and paths of a procedure")

    if question:
        plan = _plan(index, question)
    else:
        plan = _Plan()
        chosen = [task] if task else _kinds(index, target)
        if len(chosen) > 1:
            plan.unresolved.append(_ambiguous(target, "This name has several meanings. Choose a task.", [
                {"target": target, "task": kind, **({"within": within} if within else {})} for kind in chosen]).row)
        else:
            plan.targets.append(Target(target, chosen[0], "exact target", within, (section,) if section else ()))

    found: list[tuple[Target, Evidence]] = []
    reply = _Reply(index, found, plan, offset, bool(section))
    for item in plan.targets:
        if len(found) == MAX_TARGETS:
            reply.not_covered.append(_call("investigate_source", target=item.name, task=item.task, within=item.within))
            continue
        try:
            if question and item.task == "variable" and "%" not in item.name:
                item = _settle(index, item)
            found.append((item, _GATHER[item.task](index, item)))
        except _Unresolved as gap:
            plan.unresolved.append(gap.row)
    if section and found:
        total = len(found[0][1].sections.get(section, ()))
        if offset and offset >= total:
            raise ValueError(f"offset {offset} is past the end of {section}, which has {total} rows")
    return _render(reply, limit)


def _settle(index: SourceIndex, item: Target) -> Target:
    """Which variable a bare word in a question is, when the index leaves one reading."""
    name, scope = item.name, item.within.lower()
    if not scope and index.module_variables_named(name):
        return item  # the reply counts the component paths that share the name
    places = _site_procedures(index, name)
    here = bool(places[scope] or scope in _declarers(index, name)) if scope else bool(places)
    paths = _component_candidates(index, name, item.within)
    if not paths:
        return item
    if not here and len(paths) == 1:
        where = f" with a site in {item.within}" if scope else ""
        return replace(item, name=paths[0]["target"], basis=f"only indexed path ending in {name}{where}")
    if here:
        paths.insert(0, {"target": name, "task": "variable", "sites": places[scope] if scope else sum(places.values()),
                         **({"within": item.within} if scope else {})})
    raise _ambiguous(name, "Several indexed variables or component paths have this name.", paths)


def _kinds(index: SourceIndex, target: str) -> list[str]:
    """What an exact target can be when the caller does not say."""
    if index.io_for_file(target):
        return ["file"]
    path = field_path(target)
    if path is None:
        return ["file"] if "." in target else ["variable"]
    kinds = ["procedure"] if index.procedure(path) else []
    if not kinds or index.module_variables_named(path) or _component_candidates(index, path):
        kinds.append("variable")
    return kinds
