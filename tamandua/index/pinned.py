"""Source lines read only from a tree proven to be the one the facts describe.

The facts say where something is; a verification has to show the line itself.
:class:`PinnedSource` reads a checkout once, hashes exactly the bytes it read,
and refuses them unless they match the fingerprint in the facts. Every later
lookup is answered from those bytes, so a file edited meanwhile cannot slip in.

A file name arriving in a claim or a citation is only ever *compared* with the
names already read. It is never opened, so ``../../secret`` finds nothing.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

from tamandua import __version__
from tamandua.index.build import (
    IndexError_, Procedure, SourceIndex, fingerprint_of, resolve_source, source_files,
)
from tamandua.index.compare import _Side, _Site
from tamandua.index.names import _DEFINITION, _END_INTERFACE, _INTERFACE, Names
from tamandua.index.reads import _LABEL, LogicalStatement, logical_statement_spans

DEFAULT_LIMIT, MAX_LIMIT = 20, 500

#: A name after the word that opens a routine or a module, on a continued line too. It is only looked at, not
#: taken, so a comment ending in `program` does not hide the `subroutine name` after it.
_NAMED_NEXT = r"(?=(?:\s|&|![^\n]*\n)+([a-z_]\w*))"
_ROUTINE = re.compile(r"\b(?:subroutine|function|program)" + _NAMED_NEXT)
_MODULE = re.compile(r"\bmodule" + _NAMED_NEXT)


class Unverifiable(Exception):
    """Something needed as evidence is missing, stale or ambiguous."""

    def __init__(self, reason: str, message: str, **evidence: Any):
        super().__init__(message)
        self.reason, self.evidence = reason, evidence

    def json(self) -> dict[str, Any]:
        return {"reason": self.reason, "message": str(self), **self.evidence}


def digest(text: str) -> str:
    return hashlib.blake2b(text.encode("utf-8"), digest_size=16).hexdigest()


def pin(index: SourceIndex) -> dict[str, Any]:
    """What these answers are true of. Two reports with one pin describe one tree."""
    made = index.provenance
    return {"source_commit": made.source_commit, "source_version": made.source_describe,
            "source_fingerprint": made.source_fingerprint, "parser_commit": made.parser_commit,
            "index_format": made.format_version, "tamandua_version": __version__}


@dataclass(frozen=True)
class Scope:
    """One procedure's own statements, without those of procedures it contains."""

    proc: Procedure
    file: str
    start: int
    end: int
    statements: tuple[LogicalStatement, ...]
    #: The procedures this one is contained in, whose names it can use.
    hosts: tuple[Procedure, ...] = ()


@dataclass
class PinnedSource:
    index: SourceIndex
    #: Relative path -> text, from the bytes that were fingerprinted.
    files: dict[str, str]
    #: Name of the directory the paths are relative to, usually ``src``.
    prefix: str = ""
    _statements: dict[str, list[LogicalStatement]] = field(default_factory=dict)
    _definitions: dict[str, list[str]] = field(default_factory=dict)
    _defined: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    _scopes: dict[str, Scope] = field(default_factory=dict)
    #: What other modules worked out from this source and index alone, by the class that holds it.
    shared: dict[type, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def open(cls, index: SourceIndex, source: "PinnedSource | Path | str | None") -> "PinnedSource":
        """Read and prove a checkout. One already opened for this index is used again."""
        if isinstance(source, PinnedSource) and source.index is index:
            return source
        if isinstance(source, PinnedSource):
            raise Unverifiable("stale_facts", "This source was opened for other facts.")
        if source is None:
            raise Unverifiable("source_not_supplied", "No source checkout was given, so no line can be shown.")
        try:
            root = resolve_source(Path(source))
            paths = source_files(root)
            for path in paths:
                if not path.resolve().is_relative_to(root):
                    raise Unverifiable("source_outside_root", "A source file links outside the checkout; nothing "
                                       "was read.", file=path.relative_to(root).as_posix())
            contents = [(path.relative_to(root).as_posix(), path.read_bytes()) for path in paths]
        except (IndexError_, OSError, ValueError) as exc:
            raise Unverifiable("source_unusable", str(exc)) from exc
        found, wanted = fingerprint_of(contents), index.provenance.source_fingerprint
        if found != wanted:
            raise Unverifiable(
                "stale_facts", "The facts were built from other source than this checkout holds now. Rebuild them "
                "with swatplus-build, or pass the matching checkout.",
                facts_fingerprint=wanted, source_fingerprint=found)
        return cls(index, {name: data.decode("utf-8", errors="replace") for name, data in contents}, root.name)

    # ------------------------------------------------------------- lookups

    @cached_property
    def side(self) -> _Side:
        return _Side(self.index)

    @cached_property
    def names(self) -> Names:
        """What a name stands for in a routine, by import and declaration."""
        return Names(self)

    @cached_property
    def _lines(self) -> dict[str, list[str]]:
        return {name: text.splitlines() for name, text in self.files.items()}

    @cached_property
    def _folded(self) -> dict[str, str]:
        return {name: text.casefold() for name, text in self.files.items()}

    def _files_with(self, pattern: re.Pattern[str]) -> dict[str, list[str]]:
        """The files holding each name ``pattern`` finds, in order."""
        found: dict[str, list[str]] = {}
        for file, text in self._folded.items():
            for name in dict.fromkeys(pattern.findall(text)):
                found.setdefault(name, []).append(file)
        return found

    @cached_property
    def _routine_files(self) -> dict[str, list[str]]:
        """Where a routine of each name can be defined. Comments and END lines are still in it."""
        return self._files_with(_ROUTINE)

    @cached_property
    def module_files(self) -> dict[str, list[str]]:
        """Where a module of each name can be defined, in the same way."""
        return self._files_with(_MODULE)

    def file(self, name: str) -> str | None:
        """The one file read that ``name`` means, or ``None``."""
        wanted = name.replace("\\", "/").casefold()
        if self.prefix and wanted.startswith(f"{self.prefix.casefold()}/"):
            wanted = wanted[len(self.prefix) + 1:]
        exact = [item for item in self.files if item.casefold() == wanted]
        found = exact or [item for item in self.files if "/" not in wanted
                          and item.casefold().rsplit("/", 1)[-1] == wanted]
        return found[0] if len(found) == 1 else None

    def statements(self, file: str) -> list[LogicalStatement]:
        if file not in self._statements:
            self._statements[file] = logical_statement_spans(self.files[file])
        return self._statements[file]

    def lines(self, file: str, first: int, last: int) -> list[str]:
        return self._lines[file][first - 1:last]

    def definitions(self, name: str) -> list[str]:
        """Where a routine of this name is defined, interface bodies left out."""
        wanted = name.casefold()
        if wanted not in self._definitions:
            self._definitions[wanted] = [f"{file}:{line}" for file in self._routine_files.get(wanted, ())
                                         for name, line in self._defined_in(file) if name == wanted]
        return self._definitions[wanted]

    def _defined_in(self, file: str) -> list[tuple[str, int]]:
        if file not in self._defined:
            found, inside = [], 0
            for item in self.statements(file):
                code = _LABEL.sub("", item.text)
                if _END_INTERFACE.match(code):
                    inside = max(0, inside - 1)
                elif _INTERFACE.match(code):
                    inside += 1
                elif not inside and (match := _DEFINITION.match(code)):
                    found.append((match.group(2).casefold(), item.line))
            self._defined[file] = found
        return self._defined[file]

    def scope(self, name: str) -> Scope:
        key = name.strip().lower()
        if key in self._scopes:
            return self._scopes[key]
        proc = self.index.procedure(name)
        if proc is None:
            raise Unverifiable("unknown_procedure", f"No procedure named {name} is in the facts.")
        places = self.definitions(proc.name)
        if len(places) > 1:
            raise Unverifiable("ambiguous_procedure", f"{proc.name} is defined more than once.", defined_at=places)
        file = self.file(proc.path)
        bounds = re.search(r":(\d+)(?:-(\d+))?$", proc.location)
        if file is None or bounds is None or not places:
            raise Unverifiable("unlocated_procedure", f"The lines of {proc.name} could not be found in the source.")
        start, end = int(bounds.group(1)), int(bounds.group(2) or bounds.group(1))
        context = self.index.contexts.get(key)
        inner = context.contained if context else []
        self._scopes[key] = Scope(proc, file, start, end, tuple(
            item for item in self.statements(file) if start < item.line <= end
            and not any(first <= item.line <= last for first, last in inner)), tuple(
                self.index.procedures[name] for name, other in self.index.contexts.items()
                if name in self.index.procedures and self.index.procedures[name].path == proc.path
                and (start, end) in other.contained))
        return self._scopes[key]

    def other_names(self, name: str) -> list[dict[str, str]]:
        """Statements that make ``name`` reachable under another: ``=>`` or a generic interface."""
        pattern = re.compile(rf"=>\s*{re.escape(name)}\b|^(?:module\s+)?procedure\b(?!\s*\().*\b{re.escape(name)}\b",
                             re.IGNORECASE)
        return [{"at": f"{file}:{item.line}", "statement": item.text}
                for file, text in self._folded.items() if name.casefold() in text
                for item in self.statements(file) if pattern.search(item.text)]

    def conditional(self, file: str, line: int) -> bool:
        """Whether a line sits between ``#if`` and ``#endif``."""
        depth = 0
        for text in self.lines(file, 1, line):
            word = re.match(r"^\s*#\s*(if|endif)", text)
            if word:
                depth += 1 if word.group(1) == "if" else -1
        return depth > 0

    # ------------------------------------------------------------ evidence

    def site(self, scope: Scope, item: LogicalStatement) -> _Site:
        return self.side.site(scope.proc.name, item.line, item.text)

    def evidence(self, scope: Scope, item: LogicalStatement) -> dict[str, Any]:
        """One statement as a reader can check it: exact lines, and what surrounds it."""
        row = self.site(scope, item).json()
        row.pop("at")
        return {"at": f"{scope.file}:{item.line}", "end_line": item.end_line,
                "source_lines": self.lines(scope.file, item.line, item.end_line), **row}


# ------------------------------------------------------------------- paging

def paged(sections: dict[str, list[dict]], section: str = "", offset: int = 0,
          limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Each section cut to ``limit`` rows, with what was left out and how to get it.

    Naming a ``section`` returns only that one, and the counts of the rest.
    """
    if section and section not in sections:
        raise ValueError(f"section must be one of {', '.join(sections)}")
    if offset < 0 or (offset and not section):
        raise ValueError("offset must not be negative, and needs a section")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be from 1 to {MAX_LIMIT}")
    counts: dict[str, dict[str, int]] = {}
    shown: dict[str, list[dict]] = {}
    for name, rows in sections.items():
        wanted = section in ("", name)
        page = rows[offset:offset + limit] if wanted else []
        counts[name] = {"total": len(rows), "shown": len(page), "omitted": len(rows) - len(page)}
        if wanted:
            shown[name] = page
            if offset + len(page) < len(rows):
                counts[name]["next_offset"] = offset + len(page)
    return {"counts": counts, **shown}
