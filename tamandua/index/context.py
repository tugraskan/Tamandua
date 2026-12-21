"""Procedure-local lexical control regions in free-form Fortran."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

from tamandua.index.reads import (
    LogicalStatement, _DO_COUNTED, _DO_WHILE, _IF, _LABEL, _assignment, _closing,
)

_NAME = r"[A-Za-z_]\w*"
_CONSTRUCT = re.compile(rf"^({_NAME})\s*:(?!:)\s*")
_END = re.compile(rf"end\s*(if|do|select)(?:\s+({_NAME}))?$", re.IGNORECASE)
_ELSE = re.compile(rf"else(?:\s+({_NAME}))?$", re.IGNORECASE)
_SELECT = re.compile(r"select\s*case\s*\(", re.IGNORECASE)
_CASE = re.compile(r"case\s*\(", re.IGNORECASE)
_DEFAULT = re.compile(rf"case\s+default(?:\s+({_NAME}))?$", re.IGNORECASE)
_THEN = re.compile(rf"then(?:\s+({_NAME}))?$", re.IGNORECASE)
_DO = re.compile(r"do\b\s*(.*)", re.IGNORECASE)
_CONCURRENT = re.compile(r"do\s+concurrent\s*\(", re.IGNORECASE)
_UNSUPPORTED = re.compile(
    r"(?:do\s+\d|select\s+(?:type|rank)\b|#\s*(?:if|ifdef|ifndef|elif|else|endif|include)\b"
    r"|include\s+['\"])", re.IGNORECASE)
_MASK = re.compile(r"(?:where|forall)\s*\(", re.IGNORECASE)
_ARITHMETIC_IF = re.compile(r"\d+\s*,\s*\d+\s*,\s*\d+$")


@dataclass(frozen=True)
class ContextEvidence:
    line: int
    statement: str


@dataclass(frozen=True)
class ContextRegion:
    kind: str
    line: int
    statement: str
    body_start: int
    body_end: int
    prior_tests_false: tuple[ContextEvidence, ...] = ()


@dataclass(frozen=True)
class ContextNote:
    line: int
    end_line: int
    message: str


@dataclass
class ProcedureContext:
    start: int
    end: int
    regions: list[ContextRegion] = field(default_factory=list)
    ambiguous: list[ContextNote] = field(default_factory=list)
    unsupported: list[ContextNote] = field(default_factory=list)
    unresolved: ContextNote | None = None
    contained: list[tuple[int, int]] = field(default_factory=list)

    def at(self, line: int) -> tuple[str, list[ContextRegion], list[ContextNote]]:
        if not self.start <= line <= self.end or any(
                first <= line <= last for first, last in self.contained):
            return "outside_procedure", [], []
        if self.unresolved is not None:
            return "unresolved", [], [self.unresolved]
        regions = [item for item in self.regions if item.body_start <= line <= item.body_end]
        notes = [item for item in self.ambiguous if item.line <= line <= item.end_line]
        if notes:
            first = min(item.line for item in notes)
            last = max(item.end_line for item in notes)
            # Only show contexts common to the entire ambiguous source span.
            return "ambiguous", [item for item in regions
                                 if item.line < first and item.body_end >= last], notes + self.unsupported
        return ("partial" if self.unsupported else "available"), regions, self.unsupported


@dataclass
class _Block:
    kind: str
    name: str | None
    opening: LogicalStatement
    branch: LogicalStatement | None = None
    branch_kind: str = "if"
    previous: list[ContextEvidence] = field(default_factory=list)


def _classify(raw: str) -> tuple[str, str | None] | None:
    """The control marker and optional construct name on a logical statement."""
    text = _LABEL.sub("", raw)
    construct = _CONSTRUCT.match(text)
    name = construct.group(1).lower() if construct else None
    if construct:
        text = text[construct.end():]
    if match := _END.fullmatch(text):
        return f"end {match.group(1).lower()}", (match.group(2) or "").lower() or None
    if match := _ELSE.fullmatch(text):
        return "else", (match.group(1) or "").lower() or None
    if match := _DEFAULT.fullmatch(text):
        return "case default", (match.group(1) or "").lower() or None
    if match := _IF.match(text):
        if _assignment(text):  # `if(i) = ...` can be a variable named IF.
            return None
        close = _closing(text, match.end() - 1)
        if close is None or not text[match.end():close].strip():
            return "unresolved", None
        tail = text[close + 1:].strip()
        if then := _THEN.fullmatch(tail):
            if match.group(1):
                return "else if", (then.group(1) or "").lower() or None
            if then.group(1):
                return "unresolved", None
            return "if", name
        if match.group(1) or not tail or name:
            return "unresolved", None
        return ("unsupported" if _ARITHMETIC_IF.fullmatch(tail) else "logical if"), None
    if match := _SELECT.match(text):
        return ("select case", name) if _closing(text, match.end() - 1) == len(text) - 1 else (
            "unresolved", None)
    if match := _CASE.match(text):
        if _assignment(text):
            return None
        close = _closing(text, match.end() - 1)
        tail = text[close + 1:].strip().lower() if close is not None else "?"
        return ("case", tail or None) if not tail or re.fullmatch(_NAME, tail) else ("unresolved", None)
    if _UNSUPPORTED.match(text) and not _assignment(text):
        return "unresolved", None
    if match := _DO.fullmatch(text):
        if not match.group(1) or _DO_COUNTED.fullmatch(text):
            return "do", name
        bracketed = _DO_WHILE.match(text) or _CONCURRENT.match(text)
        if bracketed:
            return ("do", name) if _closing(text, bracketed.end() - 1) == len(text) - 1 else (
                "unresolved", None)
    if _MASK.match(text) and not _assignment(text):
        return "unsupported", None
    return None


def procedure_context(
    start: int, end: int, statements: Iterable[LogicalStatement],
) -> ProcedureContext:
    """Scan one procedure using balanced construct and branch boundaries."""
    result = ProcedureContext(start, end)
    statements = list(statements)
    shares_line = Counter((item.line, item.end_line) for item in statements)
    stack: list[_Block] = []

    def record(kind: str, header: LogicalStatement, first: int, last: int,
               previous: tuple[ContextEvidence, ...] = ()) -> None:
        if first <= last:
            result.regions.append(ContextRegion(kind, header.line, header.text, first, last, previous))

    def finish_branch(block: _Block, last: int) -> None:
        if block.branch is not None:
            record(block.branch_kind, block.branch, block.branch.end_line + 1, last,
                   tuple(block.previous))

    def unresolved(item: LogicalStatement, message: str) -> ProcedureContext:
        result.unresolved = ContextNote(item.line, item.end_line, f"{message}: {item.text}")
        result.regions.clear()
        return result

    for item in statements:
        marker = _classify(item.text)
        if marker is None:
            continue
        kind, name = marker
        if kind == "unresolved":
            return unresolved(item, "Unsupported or malformed control statement")
        if kind == "unsupported":
            result.unsupported.append(ContextNote(
                item.line, item.end_line, f"Control construct omitted: {item.text}"))
            continue
        if shares_line[item.line, item.end_line] > 1 and not any(
                note.line == item.line and note.end_line == item.end_line for note in result.ambiguous):
            result.ambiguous.append(ContextNote(
                item.line, item.end_line, "Several statements share this line with a control statement"))
        if kind == "logical if":
            record(kind, item, item.line, item.end_line)
            continue
        if kind in {"if", "select case", "do"}:
            stack.append(_Block(kind, name, item, item if kind == "if" else None))
            continue
        expected = ({"else if": "if", "else": "if", "case": "select case",
                     "case default": "select case", "end select": "select case"}
                    .get(kind, kind.removeprefix("end ")))
        if not stack or stack[-1].kind != expected or (name is not None and name != stack[-1].name):
            return unresolved(item, "Unmatched control statement")
        block = stack[-1]
        finish_branch(block, item.line - 1)
        if kind.startswith("end "):
            stack.pop()
            if expected != "if":
                record(block.kind, block.opening, block.opening.end_line + 1, item.line - 1)
        else:
            if kind in {"else", "else if"}:
                if block.branch is None or block.branch_kind == "else":
                    return unresolved(item, "IF branch after ELSE")
                block.previous.append(ContextEvidence(block.branch.line, block.branch.text))
            block.branch, block.branch_kind = item, kind

    if stack:
        return unresolved(stack[-1].opening, "Unclosed control construct")
    result.regions.sort(key=lambda item: (item.line, item.body_start))
    return result
