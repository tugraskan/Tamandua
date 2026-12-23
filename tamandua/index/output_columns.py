"""Trace a printed output column back to the ``WRITE`` item that fills it.

``denit`` in ``hru_nb_day.txt`` is a label SWAT+ prints from one record
(``nb_hdr``) above values it prints from another (``hnb_d(j)``), in another
routine, under a format of its own. Nothing in the source joins the two. A
reader joins them by position, and so does this module, from facts only:

* the header row, expanded to the text each component prints;
* the units row beside it, which is what the *file* says the unit is, kept
  apart from the unit the field's *declaration* comment gives;
* each ``write`` of a data row, expanded item by item through derived types;
* where the header's format and the row's format put each of them.

A column is ``resolved`` only when its place is certain and something besides
counting supports it: the characters line up, the fields are delimited, or
the two rows have the same number of fields. Names are compared as a check and
never used to move a column. The other answers are

``ambiguous``       several columns carry the label, or different writes print
                    different items there;
``label_conflict``  the place is certain, and the label names another item of
                    the same row;
``unresolved``      the place is not certain, with the reason;
``not_found``       no header row in the facts prints that label.

:func:`check_file` compares an actual file with that prediction. What it reads
is *measured* and reported apart from the static evidence.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from tamandua.index.build import IOUse, Procedure, SourceIndex, field_path, path_prefixes
from tamandua.index.layouts import Column, _Entity, _is_deferred, _Resolver, _type_name, declared_extents
from tamandua.index.output_formats import (
    SEVERAL, Cell, OutputFormat, Placement, Value, is_number, literal_lines, place, read_row, unquote,
)
from tamandua.index.reads import _closing, split_top_level

#: More header rows than this and a file is a log or a listing, not a table.
MAX_HEADERS = 8

#: Bumped when the shape of an answer changes.
OUTPUT_COLUMN_FORMAT = "1"

RESOLVED = "resolved"
AMBIGUOUS = "ambiguous"
CONFLICT = "label_conflict"
UNRESOLVED = "unresolved"
NOT_FOUND = "not_found"

#: Why a table has no units row, when more than one could be it.
SEVERAL_UNITS = "several rows are named for units"

NOT_INDEXED = ("these facts predate index format 10 and do not say how a row is laid out; "
               "rebuild them with swatplus-build")
LIMITS = (
    "Static evidence. It shows what a WRITE lists, not that a run reached it or what value it held.",
    "Character positions follow the FORMAT and declared lengths. A number too wide for its field prints as "
    "asterisks, and the compiler chooses list-directed (*) spacing beyond the leading blank.",
)

_LENGTH = re.compile(r"^\s*character\s*(?:\(\s*(?:len\s*=\s*)?(\w+)|\*\s*(\d+))", re.IGNORECASE)
_NAME = re.compile(r"[A-Za-z_]\w*")
_CALL = re.compile(r"^([A-Za-z_]\w*)\s*\(")
#: Intrinsics that give one value for one value.
_ELEMENTAL = frozenset({"trim", "adjustl", "adjustr", "real", "float", "dble", "int", "nint", "abs"})


# ------------------------------------------------------------- the row's items

@dataclass
class Item:
    """One value a ``write`` prints, or a group whose size is set at run time."""

    #: The list item it comes from, as written: ``hnb_d(j)``.
    written: str
    #: Field path, ``hnb_d%denit``. ``None`` for a literal or an expression.
    path: str | None = None
    vartype: str | None = None
    units: str | None = None
    description: str | None = None
    declared_at: str | None = None
    #: The text printed, when the source fixes it.
    text: str | None = None
    length: int | None = None
    character: bool = False
    #: How many times it repeats when that is not fixed, as written.
    repeat: str | None = None
    #: Why nothing more is known, when it could not be expanded at all.
    problem: str | None = None

    @property
    def name(self) -> str | None:
        return self.path.rpartition("%")[2] if self.path else None

    @property
    def value(self) -> Value:
        kind = re.match(r"integer|real|double\s*precision|logical", self.vartype or "", re.IGNORECASE)
        name = kind.group().lower() if kind else ""
        return Value(self.text, self.length, self.character, bool(self.repeat or self.problem),
                     "real" if name.startswith("double") else name)


def _references(text: str) -> list[tuple[str, str | None]] | None:
    """``ob(iob)%name`` -> ``[("ob", "iob"), ("name", None)]``."""
    parts: list[tuple[str, str | None]] = []
    at, text = 0, re.sub(r"\s+", "", text)
    while True:
        match = _NAME.match(text, at)
        if match is None:
            return None
        at, subscript = match.end(), None
        if at < len(text) and text[at] == "(":
            close = _closing(text, at)
            if close is None:
                return None
            subscript, at = text[at + 1:close], close + 1
        parts.append((match.group(), subscript))
        if at == len(text):
            return parts
        if text[at] != "%":
            return None
        at += 1


class _Items(_Resolver):
    """Expand a ``write`` list the way :mod:`layouts` expands a ``read`` list.

    A write list also holds literals and expressions, and here a value that
    stands for an unknown number of others matters more than its fields: it is
    kept as one group, because nothing after it has a known place.
    """

    def __init__(self, index: SourceIndex, proc: Procedure):
        super().__init__(index, proc)
        self._texts: dict[str, tuple[str | None, int | None]] = {}

    def items(self, use: IOUse) -> list[Item]:
        return [item for text in use.fields for item in self._item(text.strip())]

    def _item(self, text: str) -> list[Item]:
        literal = unquote(text)
        if literal is not None:
            return [Item(text, text=literal, length=len(literal), character=True)]
        if text.startswith("(") and _closing(text, 0) == len(text) - 1:
            inner = split_top_level(text[1:-1])
            control = next((n for n, part in enumerate(inner) if re.match(r"\s*\w+\s*=(?!=)", part)), None)
            if control:
                count = f"{inner[control]},{','.join(inner[control + 1:])}"
                return [replace(item, repeat=count) for part in inner[:control] for item in self._item(part)]
        parts = _references(text)
        if parts is None:
            return [self._expression(text)]
        if len(parts) == 1 and parts[0][1] is not None and self._root(parts[0][0]) is None:
            return [self._function(text, *parts[0])]
        return self._variable(text, parts)

    def _expression(self, text: str) -> Item:
        """An expression is one value when everything in it is one value."""
        if re.fullmatch(r"[+-]?\d+(\.\d*)?(e[+-]?\d+)?", text, re.IGNORECASE):
            return Item(text)
        joined = "//" in re.sub(r"'[^']*'|\"[^\"]*\"", "", text)
        operands = [part for part in _split_operands(text) if not re.fullmatch(r"[\d.]+(e[+-]?\d+)?", part, re.I)]
        for part in operands:
            inner = part[1:-1] if part.startswith("(") and _closing(part, 0) == len(part) - 1 else part
            found = self._item(inner.strip())
            if len(found) != 1 or found[0].repeat or found[0].problem \
                    or found[0].character != joined:
                return Item(text, problem=f"how many values {text} prints is not known")
        return Item(text, character=joined) if operands else Item(text, problem=f"{text} is not understood")

    def _function(self, text: str, name: str, argument: str) -> Item:
        if name.lower() in _ELEMENTAL and len(split_top_level(argument)) == 1:
            found = self._item(argument)
            if len(found) == 1 and not found[0].problem:
                # `trim` changes how many characters are printed, so no length.
                return Item(text, character=found[0].character, repeat=found[0].repeat)
        return Item(text, problem=f"{name} is not a variable declared here or in exactly one visible module")

    def _variable(self, text: str, parts: list[tuple[str, str | None]]) -> list[Item]:
        entity = self._root(parts[0][0])
        if entity is None:
            return [Item(text, problem=f"{parts[0][0]} is not declared here or in exactly one visible module")]
        repeat: str | None = None
        for position, (name, subscript) in enumerate(parts):
            if position:
                owner = _type_name(entity.vartype)
                problem = self._type_problem(owner, entity)
                component = self._component(owner, name) if owner and not problem else None
                if component is None:
                    return [Item(text, problem=problem or f"{text}: no component {name}")]
                entity = _Entity(component.name, component.vartype, component.declaration, component.units,
                                 component.description, component.location)
            if declared_extents(entity.declaration, entity.name):
                if subscript is None and position < len(parts) - 1:
                    repeat = f"every {name}"
                elif subscript is not None and self._is_section(subscript):
                    repeat = f"{name}({subscript})"
        self.problems = []
        problem = self._nested_type_problem(entity)
        columns = None if problem else self._expand(
            entity, "%".join(name for name, _ in parts).lower(), parts[-1][1] is not None)
        if columns is None:
            return [Item(text, problem=problem or "; ".join(self.problems) or f"{text} could not be expanded")]
        return [self._column(text, column, repeat) for column in columns]

    def _is_section(self, subscript: str) -> bool:
        for part in split_top_level(subscript):
            if ":" in part:
                return True
            if _NAME.fullmatch(part.strip()):
                entity = self._root(part.strip())
                if entity is not None and declared_extents(entity.declaration, entity.name):
                    return True
        return False

    def _type_problem(self, name: str | None, owner: _Entity) -> str | None:
        """Why a type name cannot be trusted: another module declares it too."""
        places = (self.index.output.duplicate_types if self.index.output else {}).get(name or "")
        kept = self.index.derived_type(name) if places else None
        if not places or kept is None:
            return None
        where = (owner.declared_at or "").rpartition(":")[0].removesuffix(".f90").lower()
        if where == (kept.module or "").lower():
            return None
        return f"type {name} is declared in {' and '.join(places)}, and these facts keep one of them"

    def _nested_type_problem(self, entity: _Entity, depth: int = 0) -> str | None:
        name = _type_name(entity.vartype)
        if name is None or depth > 8:
            return None
        problem = self._type_problem(name, entity)
        derived = self.index.derived_type(name)
        for part in derived.fields if derived and not problem else ():
            problem = problem or self._nested_type_problem(
                _Entity(part.name, part.vartype, part.declaration, None, None, part.location), depth + 1)
        return problem

    def _column(self, written: str, column: Column, repeat: str | None) -> Item:
        character = (column.vartype or "").lower().startswith("character")
        text, length = self._text(column) if character else (None, None)
        repeat = repeat or (f"{column.path}({column.repeat})" if column.repeat else None)
        return Item(written, column.path, column.vartype, column.units, column.description,
                    column.declared_at, text, length, character, repeat)

    def _text(self, column: Column) -> tuple[str | None, int | None]:
        """What a character variable holds, if its declared default is all it gets."""
        element = re.search(r"\((\d+)\)$", column.name)
        key = column.path + (element.group() if element else "")
        if key not in self._texts:
            match = _LENGTH.match(column.vartype or "")
            length = self._integer(match.group(1) or match.group(2)) if match else \
                1 if re.fullmatch(r"\s*character\s*", column.vartype or "", re.IGNORECASE) else None
            initial = self._initial(column.path)
            if initial and element:
                values = re.match(r"^\(/(.*)/\)$|^\[(.*)\]$", initial.strip(), re.DOTALL)
                body = split_top_level((values.group(1) or values.group(2) or "").rpartition("::")[2]) if values else []
                number = int(element.group(1))
                initial = body[number - 1] if number <= len(body) else None
            literal = unquote(initial) if initial else None
            if literal is None or length is None or self.changes(column.path):
                self._texts[key] = (None, length)
            else:
                self._texts[key] = (literal[:length].ljust(length), length)
        return self._texts[key]

    def _initial(self, path: str) -> str | None:
        root, *components = path.split("%")
        entity = self._root(root)
        initial = None
        for declared in [*self.proc.arguments, *self.proc.locals, *self.index.module_variables_named(root)]:
            if entity and declared.name.lower() == root and declared.declaration == entity.declaration:
                initial = declared.initial
        for name in components:
            field_ = self._component(_type_name(entity.vartype) or "", name) if entity else None
            if field_ is None:
                return None
            entity = _Entity(field_.name, field_.vartype, field_.declaration, None, None, field_.location)
        return initial if not components else _entity_initial(entity)

    def changes(self, path: str) -> list[str]:
        """Statements that give a header variable another value than its default."""
        root = path.split("%")[0]
        local = {item.name.lower() for item in [*self.proc.arguments, *self.proc.locals]}
        paths = self.index._writer_paths()
        found: list[str] = []
        for prefix in path_prefixes(path):
            sites = [*self.index.writers.get(prefix, ()), *(entry[1] for entry in paths.reads.get(prefix, ()))]
            for site in sites:
                owner = self.index.procedure(site.rpartition(":")[0])
                if owner is None:
                    continue
                if root in local:
                    same = owner.name == self.proc.name
                else:
                    same = all(item.name.lower() != root for item in [*owner.arguments, *owner.locals])
                if same:
                    found.append(site)
        return found


def _entity_initial(entity: _Entity | None) -> str | None:
    declarators = (entity.declaration or "").partition("::")[2] if entity else ""
    for part in split_top_level(declarators):
        name, equals, value = part.partition("=")
        if equals and field_path(name) == entity.name.lower():
            return value.strip()
    return None


def _split_operands(text: str) -> list[str]:
    """The operands of an arithmetic expression, outside brackets."""
    parts, depth, start, quote = [], 0, 0, ""
    for at, char in enumerate(text):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and char in "+-*/":
            if char in "+-" and re.search(r"\d\.?\d*e$", text[start:at], re.IGNORECASE):
                continue
            parts.append(text[start:at])
            start = at + 1
    return [part.strip() for part in [*parts, text[start:]] if part.strip()]


# ------------------------------------------------------------------- the rows

@dataclass
class Row:
    """One ``write`` to the file, laid out."""

    use: IOUse
    at: str
    format: OutputFormat | None
    items: list[Item]
    placement: Placement
    #: Innermost control region, so rows of different branches stay apart.
    branch: tuple = ()

    @property
    def fixed(self) -> bool:
        """Every character of it is in the source."""
        return bool(self.items) and all(item.text is not None and not item.repeat for item in self.items)

    @property
    def count(self) -> int | None:
        """How many values it prints, or ``None`` when that is set at run time."""
        return None if any(item.repeat or item.problem for item in self.items) else len(self.items)

    @property
    def certain(self) -> int:
        """How many leading values have a known place on the first record."""
        for number, item in enumerate(self.items):
            if item.repeat or item.problem or number >= len(self.placement.cells) \
                    or self.placement.cells[number].record:
                return number
        return len(self.items)

    @property
    def why(self) -> str:
        """Why nothing after :attr:`certain` is placed."""
        number = self.certain
        if number < len(self.items):
            item = self.items[number]
            if item.problem:
                return item.problem
            if item.repeat:
                return f"{item.written} prints a number of values set at run time"
            if number < len(self.placement.cells):
                return f"the format starts a new line at value {number + 1}"
        return self.placement.problem or f"the row prints {len(self.items)} values"

    def line(self) -> str | None:
        """The row as printed, when all of it is known."""
        if not self.fixed or self.certain < len(self.items):
            return None
        if self.placement.delimiter:
            return self.placement.delimiter.join(item.text or "" for item in self.items)
        cells = self.placement.cells
        if any(cell.start is None or cell.text is None for cell in cells):
            return None
        text = ""
        for cell in cells:
            text = text.ljust((cell.start or 1) - 1) + (cell.text or "")
        return text


@dataclass
class Label:
    """One column of the header row as a reader sees it."""

    position: int
    text: str
    start: int | None
    end: int | None
    item: Item


@dataclass
class Table:
    """A header row, and the units row printed with it when there is one."""

    header: Row
    units: Row | None
    #: Why the units row is taken for one, or why none was.
    units_basis: str
    labels: list[Label] = field(default_factory=list)


@dataclass
class OutputTable:
    file: str
    tables: list[Table]
    data: list[Row]
    #: Rows that are neither: titles, legends, captions.
    other: list[Row]
    problem: str | None = None


def _labels(row: Row) -> list[Label]:
    """The header's columns: one per value printed, blanks included.

    A header written as one long literal has its columns inside the text; those
    are split at commas when it has them and at blanks when it does not.
    """
    found: list[Label] = []
    for item, cell in zip(row.items[:row.certain], row.placement.cells):
        text = (cell.text if cell.text is not None else item.text) or ""
        words = [match for match in re.finditer(r"[^,]+" if "," in text else r"\S+", text)]
        if len(words) > 1 and (len(row.items) == 1 or "," in text or re.search(r"\S\s{2,}\S", text)):
            pieces = [(word.group(), word.start()) for word in words]
        else:
            pieces = [(text, 0)]
        for piece, offset in pieces:
            label = piece.strip()
            start = None
            if cell.start is not None and label:
                start = cell.start + offset + piece.index(label)
            found.append(Label(len(found) + 1, label, start,
                               start + len(label) - 1 if start is not None else None, item))
    return found


def _rows(index: SourceIndex, resolvers: dict[str, _Items], use: IOUse) -> list[Row]:
    """The row a write prints, or each line of text its format holds by itself."""
    row = _row(index, resolvers, use)
    lines = literal_lines(row.format.text) if row.format and not row.items and not row.format.advance else None
    if not lines:
        return [row]
    return [replace(row, items=[Item("format text", text=line, length=len(line), character=True)],
                    placement=Placement([Cell(0, 1, len(line), line)])) for line in lines]


def _row(index: SourceIndex, resolvers: dict[str, _Items], use: IOUse) -> Row:
    proc = index.procedure(use.procedure)
    format_ = index.output.formats.get(f"{use.procedure}:{use.line}") if index.output else None
    if proc is None:
        return Row(use, f"{use.procedure}:{use.line}", format_, [], Placement([]))
    resolver = resolvers.setdefault(use.procedure.lower(), _Items(index, proc))
    items = resolver.items(use)
    text = format_.text if format_ else "?not indexed"
    placement = place(text, [item.value for item in items])
    if format_ is not None and format_.advance:
        placement = Placement([], problem="the statement does not finish the line (advance=)")
    elif format_ is not None and format_.text == SEVERAL:
        placement = Placement([], problem="several write statements share this source line")
    _, regions, _ = index.context_at(use.procedure, use.line)
    branch = tuple((region.kind, region.line) for region in regions)
    return Row(use, f"{proc.path}:{use.line}", format_, items, placement, branch)


def _names_units(row: Row) -> bool:
    return any("unit" in (text or "").lower() for text in row.use.fields if not unquote(text))


def output_table(index: SourceIndex, file: str) -> OutputTable | None:
    """The rows the facts tie to one output file. ``None`` when there are none."""
    writes = [use for use in index.io_for_file(file) if use.op == "write"]
    shared = {unit: names for unit, names in (index.output.shared_units if index.output else {}).items()
              if file.strip().lower() in (name.lower() for name in names)}
    if not writes and not shared:
        return None
    if index.output is None:
        return OutputTable(file, [], [], [], NOT_INDEXED)
    if shared:
        unit, names = next(iter(shared.items()))
        return OutputTable(file, [], [], [], f"unit {unit} is opened as {' and '.join(names)}, so a write on it "
                                             "cannot be tied to one of them")
    resolvers: dict[str, _Items] = {}
    rows = [row for use in writes for row in _rows(index, resolvers, use)]
    rows.sort(key=lambda row: (row.at.rpartition(":")[0], row.use.line))
    groups: dict[tuple, list[Row]] = defaultdict(list)
    for row in rows:
        if row.fixed:
            groups[row.use.procedure, row.branch].append(row)
    # A write with no list and no text of its own prints a blank line.
    varying = [row for row in rows if not row.fixed and row.items]
    widths = {row.count for row in varying if row.count}
    tables: list[Table] = []
    other: list[Row] = []
    for group in groups.values():
        table, rest = _table(group, widths)
        other.extend(rest)
        if table is not None:
            table.labels = _labels(table.header)
            tables.append(table)
    if len(tables) > MAX_HEADERS:
        return OutputTable(file, [], [], rows, f"{len(tables)} separate rows of fixed text could each be a header, "
                                               "so this is not read as a table")
    first: dict[str, int] = {}
    for table in tables:
        key = table.header.use.procedure
        first[key] = min(first.get(key, table.header.use.line), table.header.use.line)
    data = []
    for row in varying:
        # What the header's own routine writes before it is the title.
        title = row.use.line < first.get(row.use.procedure, 0)
        (other if title else data).append(row)
    problem = None
    if not tables:
        problem = ("no row of fixed text was found for this file, so its labels are not in the facts"
                   if not any(row.fixed for row in rows) else "which fixed row is the header cannot be told")
    elif not data:
        problem = "no write of a data row is tied to this file"
    return OutputTable(file, tables, data, other, problem)


def _table(group: list[Row], widths: set[int | None]) -> tuple[Table | None, list[Row]]:
    """The header and units rows among fixed rows written together."""
    units = [row for row in group if _names_units(row)]
    named = [row for row in group if row not in units]
    if len(named) == 1:
        header = named[0]
    else:
        # Legends and captions are fixed text too. A header is told from them
        # only by having as many columns as the rows below it.
        matching = [row for row in named if len(_labels(row)) in widths and len(_labels(row)) > 1]
        if len(matching) == 2 and not units:
            units, matching = [matching[1]], matching[:1]
        if len(matching) != 1:
            return None, group
        header = matching[0]
    rest = [row for row in group if row is not header]
    if len(units) == 1:
        basis = "its variable is named for units" if _names_units(units[0]) else \
            "the second of two fixed rows with a value for every column"
        return Table(header, units[0], basis), [row for row in rest if row is not units[0]]
    return Table(header, None, SEVERAL_UNITS if units else
                 "no fixed row beside the header is known to hold units"), rest


# --------------------------------------------------------------- one column

def _normal(text: str | None) -> str:
    return re.sub(r"\s+", "", text or "").lower()


def _under(label: Label, cells: Iterable[Cell]) -> list[int] | None:
    """Values printed under the label's characters, most covered first."""
    if label.start is None or label.end is None:
        return None
    covered = []
    for number, cell in enumerate(cells):
        if cell.start is None or cell.end is None:
            return None
        shared = min(label.end, cell.end) - max(label.start, cell.start) + 1
        if shared > 0 and not cell.record:
            covered.append((-shared, number))
    return [number for _, number in sorted(covered)]


def _name_check(label: Label, row: Row, number: int) -> tuple[str, int | None]:
    """Whether the label agrees with the item under it, or names another one."""
    names = {name for name in (_normal(label.text), _normal(label.item.name)) if name}
    here = _normal(row.items[number].name)
    if here and here in names:
        return "agrees", None
    others = [n for n, item in enumerate(row.items) if n != number and _normal(item.name) in names]
    related = here and any(here in name or name in here for name in names)
    if len(others) == 1 and here and not related:
        return "names_another_item", others[0]
    return "differs", None


def _printed_unit(table: Table, label: Label) -> dict[str, Any]:
    row = table.units
    if row is None:
        return {"status": UNRESOLVED, "reason": table.units_basis}
    header, number = table.header, label.position - 1
    answer: dict[str, Any] = {"at": row.at, "row_basis": table.units_basis}
    whole = len(table.labels) == len(header.items)
    if whole and number < row.certain:
        item = row.items[number]
        same = _normal(item.name) and _normal(item.name) == _normal(label.item.name)
        if len(row.items) == len(header.items) or same:
            text = (item.text or "").strip()
            return {"status": RESOLVED, "text": text or "blank", **answer, "item": item.path or item.written,
                    **({"declared_at": item.declared_at} if item.declared_at else {})}
        return {"status": UNRESOLVED, "reason": f"the units row has {len(row.items)} values and the header "
                                                f"{len(header.items)}, and their names do not match here", **answer}
    if whole and row.count is not None and number >= len(row.items):
        return {"status": RESOLVED, "text": "none printed",
                "reason": f"the units row ends after value {len(row.items)}", **answer}
    words = _labels(row)
    under = _under(label, [Cell(0, word.start, word.end) for word in words])
    if under is not None and len(under) == 1:
        return {"status": RESOLVED, "text": words[under[0]].text, **answer, "basis": "characters line up"}
    if len(words) == len(table.labels) and all(word.text for word in words):
        return {"status": RESOLVED, "text": words[number].text, **answer, "basis": "same number of columns"}
    return {"status": UNRESOLVED, "reason": "no single unit lines up with this label", **answer}


def _whitespace(table: Table, label: Label, row: Row, number: int) -> dict[str, Any]:
    """Whether splitting the file on blanks finds this column at its position."""
    reasons = []
    before = table.labels[:label.position]
    if any(not item.text for item in before):
        reasons.append("a header column before it is blank")
    if any(" " in item.text for item in before):
        reasons.append("a header label up to it holds a blank")
    if any(a.end is not None and b.start is not None and b.start <= a.end + 1 and a.text and b.text
           for a, b in zip(before, before[1:])):
        reasons.append("two header labels up to it print with no blank between them")
    loose = [item.path or item.written for item in row.items[:number]
             if item.character and (item.text is None or len(item.text.split()) != 1)]
    if loose:
        reasons.append(f"{', '.join(loose)} can print blank or several words")
    return {"safe": not reasons, **({"reasons": reasons} if reasons else {})}


def _item_json(row: Row, number: int) -> dict[str, Any]:
    item, cell = row.items[number], row.placement.cells[number] if number < len(row.placement.cells) else Cell()
    answer: dict[str, Any] = {"item": item.path or item.written, "written_as": item.written, "position": number + 1}
    for key, value in (("type", item.vartype), ("declared_unit", item.units), ("declared_meaning", item.description),
                       ("declared_at", item.declared_at)):
        if value:
            answer[key] = value
    if item.text is not None:
        answer["fixed_text"] = item.text
    if cell.start is not None and cell.end is not None and not row.placement.delimiter:
        answer["characters"] = [cell.start, cell.end]
    return answer


def _write_json(index: SourceIndex, row: Row) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "at": row.at, "procedure": row.use.procedure, "unit": row.use.unit,
        "statement": index.read_statements.get(f"{row.use.procedure}:{row.use.line}", "unavailable")}
    if row.format is not None:
        answer["format"] = row.format.text
        if row.format.line:
            answer["format_at"] = f"{row.at.rpartition(':')[0]}:{row.format.line}"
    _, regions, _ = index.context_at(row.use.procedure, row.use.line)
    if regions:
        answer["context"] = [f"{region.line}: {region.statement}" for region in regions]
    return answer


def _match(table: Table, label: Label, row: Row) -> dict[str, Any]:
    """What one data row prints under one header label, and how that is known."""
    header, number = table.header, label.position - 1
    delimited = bool(header.placement.delimiter and row.placement.delimiter)
    checks: dict[str, Any] = {"header_fields": len(table.labels) if header.count is not None else "set at run time",
                              "row_fields": row.count if row.count is not None else "set at run time"}
    if number >= row.certain:
        where = "after" if row.certain < len(row.items) or row.placement.problem else "past"
        return {"status": UNRESOLVED, "checks": checks,
                "reason": f"column {label.position} is {where} what can be placed: {row.why}"}
    same_count = checks["header_fields"] == checks["row_fields"] and row.count is not None
    under = None if delimited else _under(label, row.placement.cells[:row.certain])
    names, other = _name_check(label, row, number)
    checks["name"] = names
    if delimited:
        checks["characters"] = "delimited"
    elif under is None:
        checks["characters"] = "unknown"
    else:
        checks["characters"] = "agree" if under[:1] == [number] else "none under label" if not under else "differ"
    answer: dict[str, Any] = {"status": RESOLVED, **_item_json(row, number), "checks": checks}
    certain = checks["characters"] in ("agree", "delimited")
    notes = []
    if names == "names_another_item" and other is not None:
        answer["label_names"] = _item_json(row, other)
        if certain:
            answer["status"] = CONFLICT
            answer["reason"] = (f"{row.items[number].path} is printed here, and the label names "
                                f"{row.items[other].path}, printed at position {other + 1}")
        else:
            answer.update(status=UNRESOLVED, reason="position and name point to different items, and the "
                                                    "characters do not settle which")
    elif not certain:
        supported = same_count or names == "agrees"
        if checks["characters"] == "unknown" and not supported:
            answer.update(status=UNRESOLVED, reason="the header and the row have different numbers of fields, and "
                                                    "neither characters nor names support this position")
        elif checks["characters"] != "unknown" and names != "agrees":
            answer.update(status=UNRESOLVED, reason="the value at this position is not printed under the label")
            if under:
                answer["under_label"] = _item_json(row, under[0])
        elif checks["characters"] != "unknown":
            notes.append("Matched by order and name. The columns drift, so the label is not printed above the value.")
        else:
            notes.append("Matched by order. The character positions are not known.")
    if answer["status"] == UNRESOLVED:
        # What stands at the position is a candidate, not the answer.
        answer = {"status": UNRESOLVED, "reason": answer["reason"], "checks": checks,
                  "candidates": [_item_json(row, number), *(answer[key] for key in ("label_names", "under_label")
                                                            if key in answer)]}
    elif not same_count and row.count is not None and header.count is not None:
        notes.append(f"The header has {checks['header_fields']} fields and the row {checks['row_fields']}.")
    if answer["status"] == RESOLVED and names == "differs":
        notes.append("The label and the item have different names. The item is what is printed here; whether the "
                     "label describes it is not checked.")
    if answer["status"] != UNRESOLVED and not delimited:
        answer["split_on_blanks"] = _whitespace(table, label, row, number)
    if notes:
        answer["notes"] = notes
    return answer


def _column(index: SourceIndex, found: OutputTable, table: Table, label: Label) -> dict[str, Any]:
    """One header column with every data row that prints under it."""
    header = table.header
    rows = [(row, _match(table, label, row)) for row in found.data]
    answer: dict[str, Any] = {"position": label.position, "label": label.text or "blank"}
    source: dict[str, Any] = {"at": header.at, "procedure": header.use.procedure,
                              "item": label.item.path or "literal text",
                              "format": header.format.text if header.format else "unknown"}
    if label.item.declared_at:
        source["declared_at"] = label.item.declared_at
    if label.start is not None and not header.placement.delimiter:
        source["characters"] = [label.start, label.end]
    answer["header"] = source
    answer["printed_unit"] = _printed_unit(table, label)
    # Rows are the same answer when they print the same item in the same way.
    merged: dict[tuple, dict[str, Any]] = {}
    for row, match in rows:
        key = (match["status"], match.get("item"), match.get("reason"))
        entry = merged.setdefault(key, {**match, "writes": []})
        entry["writes"].append(_write_json(index, row))
    sources = list(merged.values())
    if not sources:
        answer.update(status=UNRESOLVED, reason=found.problem or "no data row")
    elif len(sources) == 1:
        answer["status"] = sources[0]["status"]
        if "reason" in sources[0]:
            answer["reason"] = sources[0]["reason"]
    elif any(item["status"] == UNRESOLVED for item in sources):
        answer.update(status=UNRESOLVED, reason=f"{len(rows)} writes fill this file, and not all of them can be "
                                                "placed under this column")
    else:
        answer.update(status=AMBIGUOUS, reason=f"{len(sources)} different items are written at this position")
    answer["sources"] = sources
    return answer


def _provenance(index: SourceIndex) -> dict[str, Any]:
    source = index.provenance
    return {"source_version": source.source_describe, "source_commit": source.source_commit,
            "source_fingerprint": source.source_fingerprint, "parser_commit": source.parser_commit,
            "index_format": source.format_version, "output_column_format": OUTPUT_COLUMN_FORMAT}


def _envelope(index: SourceIndex, file: str) -> dict[str, Any]:
    return {"file": file, "evidence": "static", "provenance": _provenance(index)}


def _missing(file: str) -> str:
    return (f"no write in the facts is tied to {file}; the name may be built at run time, or belong to a unit "
            "opened in another routine")


def _other_rows(found: OutputTable) -> dict[str, Any]:
    """Writes to the file left out as titles or captions, so none is dropped unsaid."""
    sites = list(dict.fromkeys(row.at for row in found.other))
    return {"other_writes": {"count": len(sites), "at": sites[:8],
                             "why": "fixed text, or printed before the header by the routine that prints it"}} \
        if sites else {}


def trace_output_column(index: SourceIndex, file: str, column: str = "", position: int | None = None) -> dict:
    """What fills one printed column of an output file.

    ``column`` is the label as printed; ``position`` counts header columns from
    1 and picks one of several with the same label, or stands alone.
    """
    label = column.strip()
    if position is not None and (type(position) is not int or position < 1):
        raise ValueError("position must be a positive integer")
    if not label and position is None:
        raise ValueError("give a column label, a position, or both")
    answer = {**_envelope(index, file), "column": label or None, "status": NOT_FOUND}
    if position is not None:
        answer["asked_position"] = position
    found = output_table(index, file)
    if found is None:
        return {**answer, "reason": _missing(file)}
    if not found.tables:
        return {**answer, "status": UNRESOLVED, "reason": found.problem,
                "writes": [_write_json(index, row) for row in [*found.other, *found.data][:8]]}
    matches = [(table, item) for table in found.tables for item in table.labels
               if (not label or _normal(item.text) == _normal(label)) and position in (None, item.position)]
    if not matches:
        partial = [table for table in found.tables if table.header.certain < len(table.header.items)]
        if partial:
            return {**answer, "status": UNRESOLVED,
                    "reason": f"part of the header is set at run time: {partial[0].header.why}"}
        return {**answer, "reason": "no header row prints that label there" if label and position else
                "no header row prints that label" if label else "the header has no such column",
                "labels": [item.text or "blank" for item in found.tables[0].labels]}
    columns = [_column(index, found, table, item) for table, item in matches]
    if len(columns) == 1:
        answer["status"] = columns[0]["status"]
        if "reason" in columns[0]:
            answer["reason"] = columns[0]["reason"]
    else:
        places = ", ".join(str(item["position"]) for item in columns)
        answer.update(status=AMBIGUOUS, reason=f"{len(columns)} header columns match, at positions {places}; "
                                               "pass position to choose one")
        if len({item["position"] for item in columns}) < len(columns):
            answer["reason"] = f"{len(columns)} header columns match, in more than one header row"
    return {**answer, "matches": columns, **_other_rows(found), "limits": list(LIMITS)}


def list_output_columns(index: SourceIndex, file: str) -> dict:
    """Every printed column of a file, one short row each."""
    answer = {**_envelope(index, file), "status": NOT_FOUND}
    found = output_table(index, file)
    if found is None:
        return {**answer, "reason": _missing(file)}
    answer["status"] = UNRESOLVED if found.problem else "listed"
    if found.problem:
        answer["reason"] = found.problem
    answer["tables"] = []
    for table in found.tables:
        rows = []
        labels = [_normal(item.text) for item in table.labels]
        for label in table.labels:
            full = _column(index, found, table, label)
            row: dict[str, Any] = {"position": label.position, "label": full["label"], "status": full["status"],
                                   "printed_unit": full["printed_unit"].get("text", UNRESOLVED)}
            items = [source["item"] for source in full["sources"] if "item" in source]
            if items:
                row["items"] = items
                units = {source.get("declared_unit") for source in full["sources"]} - {None}
                if units:
                    row["declared_unit"] = " or ".join(sorted(units))
            if any(source["checks"]["name"] == "differs" for source in full["sources"] if "item" in source):
                row["name"] = "differs"
            if "reason" in full:
                row["reason"] = full["reason"]
            if label.text and labels.count(_normal(label.text)) > 1:
                row["repeated_label"] = True
            rows.append(row)
        entry: dict[str, Any] = {"header_at": table.header.at, "columns": rows,
                                 "units_at": table.units.at if table.units else None}
        if table.header.certain < len(table.header.items):
            entry["incomplete"] = f"columns after {len(rows)} are not listed: {table.header.why}"
        answer["tables"].append(entry)
    answer["writes_at"] = [row.at for row in found.data]
    return {**answer, **_other_rows(found), "limits": list(LIMITS)}


def output_column(index: SourceIndex, file: str, column: str = "", position: int | None = None,
                  check: Path | None = None) -> dict:
    """One column, or every column when none is asked for, with an optional file check."""
    if column.strip() or position is not None:
        answer = trace_output_column(index, file, column, position)
    else:
        answer = list_output_columns(index, file)
    if check is not None:
        answer["measured"] = check_file(index, file, check, column, position)
    return answer


# ----------------------------------------------------------- an actual file

#: Lines read from the top of a file: title, header, units and a first row,
#: with room for a legend.
CHECK_LINES = 40


def check_file(index: SourceIndex, file: str, path: Path, column: str = "", position: int | None = None) -> dict:
    """Compare the top of an actual file with what the source prints.

    Nothing is corrected. Where the file's header is not the one this source
    prints, that is the finding, and no value is read from the row. A value is
    given only when the units row is the one expected and the whole row under it
    is one the source could have printed; otherwise ``row`` says why not.
    """
    answer: dict[str, Any] = {"evidence": "measured", "path": str(path)}
    try:
        with path.open("rb") as handle:
            read = [line for _, line in zip(range(CHECK_LINES), handle)]
    except OSError as exc:
        return {**answer, "status": "not_read", "reason": f"{type(exc).__name__}: {exc.strerror or exc}"}
    lines = [line.decode("utf-8", "replace").rstrip("\r\n") for line in read]
    # A Fortran width counts bytes, so a row is measured in them.
    raw = [line.decode("latin-1") for line in read]
    found = output_table(index, file)
    expected = [(table, table.header.line()) for table in found.tables] if found else []
    expected = [(table, line) for table, line in expected if line is not None]
    if not expected:
        return {**answer, "status": "not_compared", "reason": "the source does not fix this file's header text"}
    for table, text in expected:
        # A blank row may be cut or padded at the end; nothing else may differ.
        at = next((n for n, line in enumerate(lines) if line.rstrip() == text.rstrip()), None)
        if at is not None:
            answer.update(status="header_matches", header_line=at + 1, first_line=lines[0].strip())
            same = [table, *(other for other, line in expected if other is not table and line.rstrip() == text.rstrip())]
            return {**answer, **_measured(same, lines, raw, at, column, position, found.data)}
    table, text = expected[0]
    delimiter = table.header.placement.delimiter
    want = [_normal(item.text) for item in table.labels]
    split = [[_normal(word) for word in (line.split(delimiter) if delimiter else line.split())] for line in lines]
    shared = [len(set(words) & set(want) - {""}) for words in split]
    if not shared or max(shared) * 2 < len(set(want) - {""}):
        return {**answer, "status": "header_not_found",
                "reason": f"no line in the first {CHECK_LINES} holds half of the labels this source prints"}
    at = shared.index(max(shared))
    want = want if delimiter else [word for word in want if word]
    differences = [{"position": n + 1, "source": want[n] if n < len(want) else "none",
                    "file": split[at][n] if n < len(split[at]) else "none"}
                   for n in range(max(len(want), len(split[at])))
                   if want[n:n + 1] != split[at][n:n + 1]]
    return {**answer, "status": "header_differs", "header_line": at + 1, "first_line": lines[0].strip(),
            "labels_differ": differences[:12], "labels_differ_count": len(differences),
            "reason": "the file's header is not the one this source prints" + (
                "" if differences else "; the labels are the same and their spacing is not")
            + ". The file may come from another SWAT+ version, so no value was read."}


def _units_row(table: Table, lines: list[str], at: int) -> tuple[dict[str, Any], str | None]:
    """What the line under the header is, and why the units row is not certain.

    A line is passed over as the units row only when it is the one the source
    prints. Any other line there may be data.
    """
    if table.units is None:
        if table.units_basis == SEVERAL_UNITS:
            return {"units_row": "not known"}, "the source prints several rows that could be the units row"
        return {"units_row": "none in source"}, None
    text = table.units.line()
    if text is None or table.units.use.line < table.header.use.line:
        return {"units_row": "not known"}, "the source does not fix a units row under the header"
    if at + 1 >= len(lines):
        return {"units_row": "missing"}, "the lines read end at the header, before the units row"
    line = lines[at + 1].rstrip(" ")
    if line == text.rstrip(" "):
        return {"units_row": "matches"}, None
    if not line:
        return {"units_row": "blank"}, "the line under the header is blank where the source prints units"
    return {"units_row": "differs"}, ("the line under the header is not the units row this source prints, and "
                                      "whether it is units or data is not certain")


def _measured(tables: list[Table], lines: list[str], raw: list[str], at: int, column: str, position: int | None,
              data: list[Row]) -> dict[str, Any]:
    """The first value under one column, or in ``row`` why none is given.

    ``tables`` print the same header. ``raw`` has one character per byte and
    ``lines`` is the same text decoded.
    """
    table = tables[0]
    answer, problem = _units_row(table, lines, at)
    if len({other.units.line() if other.units else None for other in tables}) > 1:
        problem = problem or "the source prints this header with different units rows"
    if problem:
        return {**answer, "row": f"not read: {problem}"}
    after = at + (2 if table.units else 1)
    if after >= len(raw) or not any(line.strip() for line in raw[after:]):
        return {**answer, "row": "no data row follows the header"}
    if not column.strip() and position is None:
        return answer
    labels = [item for item in table.labels if (not column.strip() or _normal(item.text) == _normal(column))
              and position in (None, item.position)]
    if len(labels) != 1:
        return {**answer, "row": "not read: the column is not settled"}
    number = labels[0].position - 1
    values = raw[after].rstrip("\r\n")
    found: set[str] = set()
    for row in data:
        if _match(table, labels[0], row)["status"] not in (RESOLVED, CONFLICT):
            return {**answer, "row": "not read: the column is not resolved"}
        fields, problem = read_row(values, row.placement, [item.value for item in row.items])
        if problem:
            return {**answer, "row": f"not read: line {after + 1} is not a row as {row.at} writes it: {problem}"}
        if number == len(fields) - 1 and row.placement.cells[number].end is None and not raw[after].endswith("\n"):
            return {**answer, "row": "not read: the file ends inside this row, so its last value may be cut"}
        value = fields[number].strip(" ")
        if not row.items[number].character and not is_number(value):
            return {**answer, "row": f"not read: the row prints {value} here, which is not a number"}
        found.add(value)
    if len(found) != 1:
        return {**answer, "row": "not read: the writes to this file place different values here"}
    return {**answer, "row_line": after + 1, "first_value": found.pop().encode("latin-1").decode("utf-8", "replace")}
