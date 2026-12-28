"""The format each ``write`` prints with, and where each value then lands.

An index of what a ``write`` lists says which values a row holds. It does not
say where they are printed: that is the format's doing, and SWAT+ keeps it
apart from the list (``write (2020,104) ...`` with ``104 format (...)`` sixty
lines below). :func:`file_formats` collects the formats at build time and
:func:`place` lays values out under one. :func:`read_row` goes the other way: it
splits an actual line into the values, and only when all of it is a line that
format could have printed.

:class:`OutputFacts` is the facts section this adds. It also carries the two
things that make a lookup by name unsafe, and that nothing else records: a unit
number opened as more than one output file, and a type name declared in more
than one module, of which ``types`` keeps only one.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from tamandua.index.reads import _closing, _skip_literal, split_top_level

_LABEL = re.compile(r"^(\d+)\s+")
_FORMAT = re.compile(r"^format\s*(\(.*\))\s*$", re.IGNORECASE | re.DOTALL)
_WRITE = re.compile(r"^write\s*\(", re.IGNORECASE)
_IF = re.compile(r"^if\s*\(", re.IGNORECASE)
_KEYWORD = re.compile(r"^\s*([A-Za-z_]\w*)\s*=(?!=)\s*")

#: Several ``write`` statements share the line, so the site names no one format.
SEVERAL = "?several"


@dataclass(frozen=True)
class OutputFormat:
    """What one ``write`` prints with.

    ``text`` is ``*`` for list-directed output, the format with its outer
    parentheses, or ``?`` and what the statement names when that is not a
    literal or a label in the same procedure.
    """

    text: str
    #: Line of the ``format`` statement, when a label names one.
    line: int | None = None
    #: ``advance=`` as written, lowercased. ``no`` leaves the row unfinished.
    advance: str | None = None

    def encode(self) -> str:
        return f"{self.line or ''}:{self.advance or ''}:{self.text}"

    @classmethod
    def decode(cls, value: str) -> "OutputFormat":
        line, advance, text = value.split(":", 2)
        return cls(text, int(line) if line else None, advance or None)


@dataclass
class OutputFacts:
    #: ``procedure:line`` of a write, as ``writers`` names a site.
    formats: dict[str, OutputFormat] = field(default_factory=dict)
    #: Unit number -> every output file opened on it, where there are several.
    shared_units: dict[str, list[str]] = field(default_factory=dict)
    #: Lowercased type name -> each declaration, where there are several.
    duplicate_types: dict[str, list[str]] = field(default_factory=dict)


def unquote(text: str) -> str | None:
    """The value of a character literal, or ``None`` when it is not just one."""
    text = text.strip()
    if len(text) < 2 or text[0] not in "'\"" or _skip_literal(text, 0) != len(text) \
            or text[-1] != text[0]:
        return None
    return text[1:-1].replace(text[0] * 2, text[0])


def _write_format(statement: str, labels: dict[str, tuple[int, str]]) -> OutputFormat | None:
    """The format of a ``write`` statement; ``None`` when it is not one."""
    match = _IF.match(statement)
    if match:
        close = _closing(statement, match.end() - 1)
        statement = statement[close + 1:].strip() if close is not None else ""
    match = _WRITE.match(statement)
    close = _closing(statement, match.end() - 1) if match else None
    if match is None or close is None:
        return None
    chosen: str | None = None
    advance: str | None = None
    for position, spec in enumerate(split_top_level(statement[match.end():close])):
        keyword = _KEYWORD.match(spec)
        name = keyword.group(1).lower() if keyword else None
        value = spec[keyword.end():].strip() if keyword else spec.strip()
        if name == "fmt" or (name is None and position == 1):
            chosen = value
        elif name == "advance":
            advance = (unquote(value) or f"?{value}").strip().lower()
    if chosen is None:
        return OutputFormat("?none", advance=advance)
    if chosen == "*":
        return OutputFormat("*", advance=advance)
    if chosen.isdigit():
        line, text = labels.get(chosen, (None, f"?{chosen}"))
        return OutputFormat(text, line, advance)
    literal = unquote(chosen)
    return OutputFormat(literal.strip() if literal else f"?{chosen}", advance=advance)


def file_formats(procedure: str, statements: Iterable) -> dict[str, OutputFormat]:
    """Every ``write`` format in one procedure, by site."""
    labels: dict[str, tuple[int, str]] = {}
    bodies: list[tuple[int, str]] = []
    for item in statements:
        label = _LABEL.match(item.text)
        text = item.text[label.end():] if label else item.text
        found = _FORMAT.match(text) if label else None
        if label and found:
            labels[label.group(1)] = (item.line, found.group(1))
        else:
            bodies.append((item.line, text))
    formats: dict[str, OutputFormat] = {}
    for line, text in bodies:
        found_format = _write_format(text, labels)
        if found_format is not None:
            site = f"{procedure}:{line}"
            formats[site] = OutputFormat(SEVERAL) if site in formats else found_format
    return formats


# ---------------------------------------------------------------- layout

@dataclass(frozen=True)
class Value:
    """One value to print: its characters if known, or how many there are."""

    text: str | None = None
    #: Declared length of a character value. ``None``: not known, or a number.
    length: int | None = None
    character: bool = False
    #: Set when this stands for a number of values the source does not fix.
    repeats: bool = False
    #: ``integer``, ``real`` or ``logical``; empty when the type is not known.
    kind: str = ""


@dataclass
class Cell:
    """Where one value is printed. Columns count from 1; ``end`` is inclusive."""

    record: int = 0
    start: int | None = None
    end: int | None = None
    #: The characters printed, padded or cut to the field, when known.
    text: str | None = None
    #: The edit descriptor it prints under. ``None`` for list-directed output.
    edit: "_Edit | None" = None
    #: What the format prints between the value before it and this one.
    gap: str = ""


@dataclass
class Placement:
    cells: list[Cell]
    #: ``,`` when that and only that is printed between each pair of values.
    delimiter: str | None = None
    #: Why the values after some point have no known place.
    problem: str | None = None
    #: What the format prints after the last value.
    tail: str = ""
    #: The format holds an edit that changes how numbers look (``1p``, ``sp``).
    restyled: bool = False


@dataclass
class _Edit:
    kind: str  # data, literal, skip, record, stop, group, other
    text: str = ""
    width: int | None = None
    #: ``None`` for an unlimited repeat, ``*(...)``.
    repeat: int | None = 1
    children: list["_Edit"] = field(default_factory=list)
    #: Digits after the point, or the least digits of an integer.
    decimals: int | None = None
    #: Digits of the exponent, when the format says.
    exponent: int | None = None


_DATA = re.compile(r"(en|es|ex|dt|[ibozfedgla])\s*(\d+)?(?:\s*\.\s*(\d+))?(?:\s*e\s*(\d+))?", re.IGNORECASE)
_IGNORED = re.compile(r"[+-]?\d+\s*p|sp|ss|s|bn|bz|r[udzncp]", re.IGNORECASE)
_RESTYLED = re.compile(r"[1-9]\s*p|sp", re.IGNORECASE)
_TAB = re.compile(r"t[lr]?\s*\d+", re.IGNORECASE)


class FormatError(ValueError):
    """A format this reader does not understand, said rather than guessed."""


def parse_format(text: str) -> list[_Edit]:
    text = text.strip()
    if not text.startswith("(") or _closing(text, 0) != len(text) - 1:
        raise FormatError(f"not a bracketed format: {text}")
    return _edits(text[1:-1])


def _edits(text: str) -> list[_Edit]:
    found: list[_Edit] = []
    at = 0
    while at < len(text):
        char = text[at]
        if char in " \t,":
            at += 1
        elif char in "'\"":
            end = _skip_literal(text, at)
            found.append(_Edit("literal", unquote(text[at:end]) or ""))
            at = end
        elif char == "/":
            found.append(_Edit("record"))
            at += 1
        elif char == ":":
            found.append(_Edit("stop"))
            at += 1
        elif match := _TAB.match(text, at):
            found.append(_Edit("other", match.group()))
            at = match.end()
        elif match := _IGNORED.match(text, at):
            at = match.end()
        else:
            count = re.compile(r"\d+|\*").match(text, at)
            repeat = None if count and count.group() == "*" else int(count.group()) if count else 1
            at = count.end() if count else at
            while at < len(text) and text[at] in " \t":
                at += 1
            if at < len(text) and text[at] in "xX":
                found.append(_Edit("skip", width=repeat))
                at += 1
            elif at < len(text) and text[at] == "/":
                found.extend(_Edit("record") for _ in range(repeat or 1))
                at += 1
            elif at < len(text) and text[at] == "(":
                close = _closing(text, at)
                if close is None:
                    raise FormatError("unbalanced parentheses")
                found.append(_Edit("group", repeat=repeat, children=_edits(text[at + 1:close])))
                at = close + 1
            elif match := _DATA.match(text, at):
                width = int(match.group(2)) if match.group(2) else 0
                found.append(_Edit("data", match.group(1).lower(), width or None, repeat,
                                   decimals=int(match.group(3)) if match.group(3) else None,
                                   exponent=int(match.group(4)) if match.group(4) else None))
                at = match.end()
            else:
                raise FormatError(f"edit descriptor not understood at {text[at:at + 12]!r}")
    return found


def _has_data(edits: Sequence[_Edit]) -> bool:
    return any(item.kind == "data" or _has_data(item.children) for item in edits)


def _walk(edits: Sequence[_Edit]):
    for item in edits:
        if item.kind not in ("group", "data"):
            yield item
            continue
        done = 0
        while item.repeat is None or done < item.repeat:
            if item.kind == "data":
                yield item
            else:
                yield from _walk(item.children)
            done += 1
            if item.repeat is None and not _has_data([item]):
                return


def _descriptors(edits: list[_Edit]):
    """Edits in the order used, going back as Fortran does when values remain."""
    yield from _walk(edits)
    if not _has_data(edits):
        return
    # Format control reverts to the last group that closed, on a new record.
    last = max((n for n, item in enumerate(edits) if item.kind == "group"), default=0)
    tail = edits[last:]
    while _has_data(tail):
        yield _Edit("record", "reverted")
        yield from _walk(tail)


def _fit(value: Value, width: int | None) -> str | None:
    """A character value as an ``Aw`` field prints it."""
    if value.text is None:
        return None
    if width is None or width == len(value.text):
        return value.text
    # Wider than the value: right-justified. Narrower: the leftmost characters.
    return value.text.rjust(width) if width > len(value.text) else value.text[:width]


def place(text: str, values: Sequence[Value]) -> Placement:
    """Lay ``values`` out under a format: ``*`` or the bracketed text.

    Column numbers stop being given at the first value whose width the source
    does not fix, and values stop being placed at the first whose number is
    not fixed. Neither is estimated.
    """
    if text == "*":
        return _place_list_directed(values)
    if text.startswith("?"):
        return Placement([], problem=f"the format is not known ({text[1:]})")
    try:
        edits = _descriptors(parse_format(text))
    except FormatError as exc:
        return Placement([], problem=str(exc))
    cells: list[Cell] = []
    gaps: list[str] = []
    column: int | None = 1
    record, gap, tail, pending = 0, "", "", iter(values)
    value = next(pending, None)
    problem: str | None = None
    for edit in edits:
        if edit.kind == "record":
            record, column, gap = record + 1, 1, gap + "\n"
        elif edit.kind == "stop":
            if value is None:
                break
        elif edit.kind == "literal":
            gap += edit.text
            tail = gap
            column = None if column is None else column + len(edit.text)
        elif edit.kind == "skip":
            gap += " " * (edit.width or 1)
            column = None if column is None else column + (edit.width or 1)
        elif edit.kind == "other":
            # Tabs move the column without printing; rows that use one are few.
            gap, column = gap + "?", None
        else:
            if value is None:
                break
            if value.repeats:
                problem = "a value list sized at run time starts here"
                break
            width = edit.width
            if width is None and value.character and edit.text in ("a", "g"):
                width = value.length
            start = column
            column = None if column is None or width is None else column + width
            cells.append(Cell(record, start, column - 1 if column is not None else None,
                              _fit(value, width) if value.character else None, edit, gap))
            gaps.append(gap)
            gap = tail = ""
            value = next(pending, None)
    if value is not None and problem is None:
        problem = "the format prints no more values"
    between = gaps[1:]
    delimiter = "," if between and all(item.strip(" ") == "," for item in between) else None
    restyled = bool(_RESTYLED.search(re.sub(r"'[^']*'|\"[^\"]*\"", "", text)))
    return Placement(cells, delimiter, problem, tail, restyled)


def literal_lines(text: str) -> list[str] | None:
    """What a format prints with no values: SWAT+ keeps some headers in one."""
    if not text.startswith("("):
        return None
    lines = [""]
    try:
        for edit in _walk(parse_format(text)):
            if edit.kind == "record":
                lines.append("")
            elif edit.kind == "literal":
                lines[-1] += edit.text
            elif edit.kind == "skip":
                lines[-1] += " " * (edit.width or 1)
            elif edit.kind == "other":
                return None
            else:  # a value, or `:`, with none left to print
                break
    except FormatError:
        return None
    return [line for line in lines if line.strip()]


def _place_list_directed(values: Sequence[Value]) -> Placement:
    """``*``: a leading blank, then character values with nothing between them.

    The standard fixes only that much. A number's width is the compiler's
    choice, so nothing after one has a known column.
    """
    cells: list[Cell] = []
    column: int | None = 2
    for value in values:
        if value.repeats:
            return Placement(cells, problem="a value list sized at run time starts here")
        width = value.length if value.character else None
        start = column if value.character else None
        column = None if column is None or width is None else column + width
        cells.append(Cell(0, start, column - 1 if column is not None else None, value.text))
    return Placement(cells)


# ---------------------------------------------------------- an actual line

_INTEGER = r"-?(?:0|[1-9]\d*)"
_LIKE_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[ED]?[+-]?\d+)?|\*+|[+-]?(?:nan|inf(?:inity)?)", re.IGNORECASE)
_NOT_FINITE = re.compile(r"[+-]?(?:nan|inf(?:inity)?)", re.IGNORECASE)


def _number_pattern(edit: _Edit, kind: str) -> str | None:
    """What a number looks like under a descriptor; ``None`` if not covered."""
    digits = edit.decimals
    if edit.text == "i":
        return rf"-?\d{{{digits},}}" if digits else _INTEGER
    if edit.text == "l":
        return "[TF]"
    if edit.text == "f" and digits is not None:
        return rf"-?(?:0|[1-9]\d*)?\.\d{{{digits}}}"
    if edit.text in ("e", "d", "es") and digits:
        power = rf"[ED][+-]\d{{{edit.exponent}}}" if edit.exponent else r"(?:[ED][+-]\d\d|[+-][1-9]\d\d)"
        zero = rf"0{{{digits}}}[ED][+-]0{{{edit.exponent or 2}}}"
        if edit.text == "es":
            return rf"-?(?:[1-9]\.\d{{{digits}}}{power}|0\.{zero})"
        return rf"-?0?\.(?:[1-9]\d{{{digits - 1}}}{power}|{zero})"
    if edit.text == "g" and edit.width is None:
        # A type decides here, and a real always prints its decimal point.
        real = r"-?(?:(?:0|[1-9]\d*)\.\d*|\d\.\d+E[+-]?\d{1,3})"
        return {"integer": _INTEGER, "real": real, "logical": "[TF]"}.get(kind, rf"{_INTEGER}|{real}")
    return None


def _in_range(token: str) -> bool:
    """Whether a double can hold it: ``0.1E+999`` is digits, not a value."""
    text = re.sub(r"(?<=\d)([+-]\d+)$", r"E\1", token.upper().replace("D", "E"))
    number = float(text)
    return math.isfinite(number) and (number != 0 or not re.search(r"[1-9]", text.partition("E")[0]))


def _number_problem(text: str, edit: _Edit, kind: str) -> str | None:
    pattern = _number_pattern(edit, kind)
    if pattern is None:
        return f"prints under {edit.text.upper()}{edit.width or ''}, which is not checked"
    # A number ends at the right edge of its field, so only the left is padded.
    token = text.lstrip(" ") if edit.width else text.strip(" ")
    if not token:
        return "is blank where a number is printed"
    if set(token) == {"*"}:
        return "is asterisks: the number did not fit its field"
    if edit.text not in ("i", "l") and kind != "integer" and _NOT_FINITE.fullmatch(token):
        return None
    if not re.fullmatch(pattern, token):
        return "is not a number as this format prints one, ending at the edge of its field"
    if edit.width and len(token) < edit.width and re.match(r"-?\.", token):
        return "lacks the zero before its decimal point, so its left side may be cut"
    if edit.text != "l" and token not in ("T", "F") and not _in_range(token):
        return "has an exponent no real number reaches"
    return None


def _text_problem(text: str, cell: Cell, value: Value) -> str | None:
    width = (cell.edit.width if cell.edit else None) or value.length
    if width is not None and len(text) > width:
        return f"has {len(text)} characters where {width} are printed"
    if not text:
        return "is empty where text is printed"
    if len(text) != width and _LIKE_NUMBER.fullmatch(text.strip(" ")):
        # Text is padded to its declared length, and a number is not.
        return "looks like a number where text is printed"
    if cell.text is not None:
        return None if text.rstrip(" ") == cell.text.rstrip(" ") else "is not the text the source prints there"
    if value.length is None:
        return None
    pad = max(0, len(text) - value.length)
    if text[:pad].strip(" ") or (text.strip(" ") and text[pad:pad + 1] == " "):
        return "does not start at the left edge of its field, as text does"
    return None


def read_row(line: str, placement: Placement, values: Sequence[Value]) -> tuple[list[str], str | None]:
    """The values on an actual line, or why the line cannot be trusted.

    One value out of place moves every value after it, so the whole line is
    checked and not just the field asked for: its length, the text between the
    values, and each value against its descriptor and type. The reason names a
    value by number and never quotes the line. ``line`` has one character per
    byte, because that is what a Fortran width counts.
    """
    cells = placement.cells
    if placement.problem or len(cells) != len(values) or any(cell.record for cell in cells) \
            or any(value.repeats for value in values):
        return [], "the source does not fix the whole row, so an actual one cannot be checked"
    if not cells or any(cell.edit is None for cell in cells):
        return [], "list-directed (*) spacing is the compiler's choice, so an actual row cannot be checked"
    if placement.restyled:
        return [], "the format changes how numbers are printed (P or SP), which is not checked"
    if not line.strip(" "):
        return [], "the line is blank"
    if any(ord(char) < 32 or ord(char) == 127 for char in line):
        return [], "the line holds a control character"
    if all(cell.start is not None and cell.end is not None for cell in cells):
        length = (cells[-1].end or 0) + len(placement.tail)
        if len(line) != length:
            return [], f"the line has {len(line)} characters and the source prints {length}"
        for number, cell in enumerate(cells, 1):
            before = cells[number - 2].end or 0 if number > 1 else 0
            if line[before:(cell.start or 1) - 1] != cell.gap:
                return [], f"the characters before value {number} are not the ones the format prints"
        if line[cells[-1].end or 0:] != placement.tail:
            return [], "the characters after the last value are not the ones the format prints"
        found = [line[(cell.start or 1) - 1:cell.end] for cell in cells]
    elif placement.delimiter:
        found = line.split(placement.delimiter)
        if len(found) != len(cells):
            return [], f"the line has {len(found)} fields and the source prints {len(cells)}"
    else:
        return [], "the source does not fix where each value is printed"
    for number, (text, cell, value) in enumerate(zip(found, cells, values), 1):
        edit = cell.edit
        assert edit is not None
        if (edit.text == "a" or (edit.text == "g" and value.character)) != value.character:
            problem: str | None = "has a type that does not go with its format"
        elif value.character:
            problem = _text_problem(text, cell, value)
        else:
            problem = _number_problem(text, edit, value.kind)
        if problem:
            return [], f"value {number} {problem}"
    return found, None


def is_number(text: str) -> bool:
    """Whether a printed number is one: not ``NaN`` or ``Infinity``."""
    return not _NOT_FINITE.fullmatch(text.strip())
