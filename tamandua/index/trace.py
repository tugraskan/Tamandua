"""Static variable evidence assembled from an existing source index."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from tamandua.index.build import SourceIndex, field_path, path_prefixes
from tamandua.index.layouts import _type_name
from tamandua.index.operator_effects import describe_use, field_operations
from tamandua.index.reads import _assignment, split_top_level

TRACE_SECTIONS = (
    "declarations", "inputs", "possible_copy_inputs", "writes", "possible_record_writes",
    "uses", "outputs", "possible_record_outputs",
)
TRACE_DEFAULT_LIMIT = 8
TRACE_MAX_LIMIT = 20


def _initializer(declaration: str | None, name: str) -> str | None:
    _, _, declarators = (declaration or "").partition("::")
    for text in split_top_level(declarators):
        assigned = _assignment(text)
        if assigned is not None and field_path(assigned[0]) == name.lower():
            return assigned[2] if assigned[1] == "=" else f"=> {assigned[2]}"
    return None


def _declaration_row(item: Any, path: str, at: str, **owner: str) -> dict:
    data = {
        "target": path, "at": at, **owner, "type": item.vartype,
        "declaration": item.declaration, "units": item.units, "description": item.description,
        "initializer": getattr(item, "initial", None) or _initializer(item.declaration, item.name),
    }
    return {key: value for key, value in data.items() if value is not None}


def _declarations(index: SourceIndex, path: str) -> list[dict]:
    root, *components = path.split("%")
    roots = [
        (item, _declaration_row(item, root, f"{item.module}:{item.line}", module=item.module))
        for item in index.module_variables_named(root)
    ]
    roots.extend(
        (item, _declaration_row(item, root, f"{proc.path}:{item.line}", procedure=proc.name, kind=kind))
        for proc in sorted(index.procedures.values(), key=lambda candidate: candidate.name.lower())
        for kind, declarations in (("argument", proc.arguments), ("local", proc.locals))
        for item in declarations if item.name.lower() == root
    )
    found = []
    for item, first in roots:
        chain = [first]
        target = root
        for component in components:
            type_name = _type_name(item.vartype) or _type_name(item.declaration)
            derived = index.derived_type(type_name) if type_name else None
            field = next((part for part in derived.fields if part.name.lower() == component), None) if derived else None
            if field is None:
                break
            target = f"{target}%{component}"
            chain.append(_declaration_row(field, target, field.location, declared_in=field.type_name))
            item = field
        row = dict(chain[-1])
        if len(chain) > 1:
            row["via"] = chain[:-1]
        if target != path:
            row["match"] = "unresolved_component"
        found.append(row)
    return found


def _site(index: SourceIndex, procedure: str, line: int) -> dict:
    proc = index.procedure(procedure)
    return {"at": f"{proc.path if proc else procedure}:{line}", "procedure": procedure, "line": line}


def _site_context(index: SourceIndex, procedure: str, line: int) -> dict:
    status, regions, notes = index.context_at(procedure, line)
    context = []
    for region in regions:
        row = {"kind": region.kind, "line": region.line, "statement": region.statement}
        if region.prior_tests_false:
            row["prior_tests_false"] = [asdict(test) for test in region.prior_tests_false]
        context.append(row)
    result: dict[str, Any] = {}
    if context:
        result["context"] = context
    if status != "available":
        result["context_status"] = status
    if notes:
        result["context_notes"] = [asdict(note) for note in notes]
    return result


def _operator_rows(index: SourceIndex, procedure: str, line: int, target: str, path: str) -> dict:
    """The record operators behind one write, and what each does to the field."""
    rows = []
    for use in index.operators_by_site().get((procedure.lower(), line), ()):
        if use.target and field_path(use.target) == target:
            row: dict[str, Any] = {"operator": describe_use(index, use)}
            if use.resolved and target != path:
                effect = field_operations(index, use, path[len(target) + 1:].partition("%")[0])
                if effect:
                    row["field_effect"] = effect
            rows.append(row)
    return {"operators": rows} if rows else {}


def _input_rows(index: SourceIndex, target: str) -> list[dict]:
    rows = []
    seen = set()
    for _, site, _, file in index._writer_paths().reads.get(target, ()):
        if site not in seen:
            procedure, _, line = site.rpartition(":")
            rows.append({
                **_site(index, procedure, int(line)), "target": target, "file": file,
                "statement": index.read_statements.get(site, "unavailable"),
            })
            seen.add(site)
    return rows


def variable_evidence(index: SourceIndex, path: str) -> dict[str, list[dict]]:
    """Every row for one normalised path, by section, unpaged and in display order."""
    prefixes = path_prefixes(path)
    evidence: dict[str, list[dict]] = {key: [] for key in TRACE_SECTIONS}
    evidence["declarations"] = _declarations(index, path)
    for target in prefixes:
        possible = target != path
        match = "possible_record" if possible else "exact"
        statements = {(row.procedure.lower(), row.line): row.raw
                      for row in index.writer_statements.get(target, ())}
        for site in index.writers_of(target):
            procedure, _, line = site.rpartition(":")
            if line.isdecimal():
                number = int(line)
                evidence["possible_record_writes" if possible else "writes"].append({
                    **_site(index, procedure, number), "match": match, "target": target,
                    "expression": statements.get((procedure.lower(), number), "unavailable"),
                    **_operator_rows(index, procedure, number, target, path),
                })
        evidence["inputs"].extend({**row, "match": match} for row in _input_rows(index, target))
        if not index.reads_indexed:
            continue
        for item in dict.fromkeys(index.reads.get(target, ())):
            if possible and item.kind != "output":
                continue
            category = ("possible_record_outputs" if possible else "outputs") if item.kind == "output" else "uses"
            evidence[category].append({
                **_site(index, item.procedure, item.line), "match": match, "target": target,
                "kind": item.kind, "detail": item.detail,
                "statement": index.read_statements.get(item.site, "unavailable"),
            })

    writes_by_site = {(row["procedure"].lower(), row["line"]): row for row in evidence["writes"]}
    for copy in index.copies_to(path):
        source = copy.source_path
        written = writes_by_site.get((copy.procedure.lower(), copy.line))
        if copy.op != "=" or not source or source == path or written is None:
            continue
        for row in _input_rows(index, source):
            if row["procedure"].lower() == copy.procedure.lower() and row["line"] < copy.line:
                evidence["possible_copy_inputs"].append({
                    **row, "match": "possible_copy", "via": {"at": written["at"], "target": path,
                                                             "expression": written["expression"]},
                })
    for category, items in evidence.items():
        if category != "declarations":
            items.sort(key=lambda item: (item["at"].rsplit(":", 1)[0], item["line"],
                                         item["target"], item.get("kind", ""), item.get("detail") or ""))
    return evidence


def trace_variable(index: SourceIndex, variable: str, *, section: str = "",
                   offset: int = 0, limit: int = TRACE_DEFAULT_LIMIT) -> dict:
    """Trace exact lexical paths and label any inference from an ancestor record."""
    path = field_path(variable)
    if path is None:
        raise ValueError("variable must be a Fortran name or component path")
    if section and section not in TRACE_SECTIONS:
        raise ValueError(f"section must be one of {', '.join(TRACE_SECTIONS)}")
    if type(offset) is not int or offset < 0 or (offset and not section):
        raise ValueError("offset must be a nonnegative integer and requires a section when nonzero")
    if type(limit) is not int or not 1 <= limit <= TRACE_MAX_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {TRACE_MAX_LIMIT}")

    evidence = variable_evidence(index, path)

    notes = ["Static source evidence by exact path with subscripts collapsed. Possible record sites "
             "name an ancestor of the requested field. Possible copy inputs cite an earlier READ "
             "in the same routine and one indexed copy. The trace does not resolve aliases, calls, "
             "reaching definitions, runtime order or output columns."]
    if len(evidence["declarations"]) > 1:
        notes.append("Multiple declaration candidates share this spelling. The indexed sites are lexical matches.")
    if not index.provenance.logical_if_writers_indexed:
        notes.append("These older facts omit logical IF assignments.")
    if not index.provenance.nested_target_writers_indexed:
        notes.append("These older facts omit assignments with brackets inside a subscript of the target. "
                     "Rebuild with swatplus-build.")
    if not index.reads_indexed:
        notes.append("Uses and outputs require an RHS sidecar with read facts. Assignment text may also be unavailable.")
    if index.operators is None:
        notes.append("These older facts do not say which functions whole-record operators call.")
    if not index.contexts:
        notes.append("Lexical control context is unavailable in these facts.")

    counts = {}
    rows = {}
    contexts: dict[tuple[str, int], dict] = {}
    for category in (section,) if section else TRACE_SECTIONS:
        items = evidence[category]
        page = items[offset:offset + limit]
        counts[category] = {"total": len(items), "shown": len(page), "omitted": len(items) - len(page)}
        if offset + len(page) < len(items):
            counts[category]["next_offset"] = offset + len(page)
        if category != "declarations":
            for row in page:
                site = (row["procedure"], row["line"])
                if site not in contexts:
                    contexts[site] = _site_context(index, *site)
                row.update(contexts[site])
        rows[category] = page
    return {
        "variable": variable, "path": path, "counts": counts, **rows, "notes": notes,
        "details": "Pass section and its next_offset as offset to get the next page, or choose a larger limit.",
    }
