"""Whole-record operators: which function ``a = a / b`` really calls.

SWAT+ adds, scales and averages whole derived-type records. ``hrc_a(j) =
hrc_a(j) / time%yrs_prt`` looks like arithmetic but runs
``carbon_residue_gl_div``, a function bound to ``/`` by an ``interface operator
(/)`` block. Neither ``callers`` nor ``writers`` could see that: the parser
records ``call`` statements and ``name(...)`` references, and an operator is
neither.

This module reads the interface blocks, types both operands of each operator
from their declarations, and applies the Fortran rule for picking a specific
procedure -- type, kind and rank must all match -- to the overloads visible at
that statement. The set it resolves is narrow on purpose:

* **resolved** -- both operands have a known type and rank and exactly one
  visible overload accepts them.
* **unresolved** -- a record operand is involved and anything is missing: an
  operand whose type is not known, two overloads that both match, none that
  does, polymorphism, type-bound generics, conditional compilation. The reason
  and the overloads that remain possible are kept. A lone possible overload is
  still only a possibility.
* **intrinsic** arithmetic, on numbers, is not recorded at all.

Nothing here runs at serving time. The build stores the facts below, and
:mod:`tamandua.index.operator_effects` reads them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator

from tamandua.index.reads import (
    _ALLOCATE, _CALL, _CASE, _CONSTRUCT_NAME, _DO_COUNTED, _DO_WHILE, _IF, _IO, _KEYWORD,
    _LABEL, _NAME, _NUMBER, _SELECT, _WHERE, _assignment, _closing, _skip_literal,
    LogicalStatement, logical_statement_spans, split_top_level,
)

# ------------------------------------------------------------------- facts


@dataclass(frozen=True)
class OperatorInterface:
    """One specific procedure named by an ``interface operator`` block."""

    operator: str
    procedure: str
    #: The module declaring the block, or the procedure it is local to.
    scope: str
    file: str
    line: int


@dataclass(frozen=True)
class RecordComponent:
    name: str
    line: int
    #: The declared default, which a component nothing assigns keeps.
    initial: str | None = None


@dataclass
class RecordType:
    """A record type an operator function takes or returns.

    Keyed ``module%type``: SWAT+ declares ``salt_balance`` in two modules, and
    an overload for one does not accept the other.
    """

    name: str
    module: str
    file: str
    components: list[RecordComponent] = field(default_factory=list)


@dataclass
class OperatorFunction:
    """A procedure bound to an operator, with its executable statements."""

    name: str
    module: str | None
    file: str
    line: int
    end_line: int
    arguments: list[tuple[str, str]] = field(default_factory=list)
    result: str | None = None
    #: ``module%type`` for a record, else the intrinsic type.
    result_type: str | None = None
    body: list[tuple[int, str]] = field(default_factory=list)
    #: Why the signature could not be read, so nothing resolves to it.
    unsupported: str | None = None


@dataclass
class OperatorUse:
    """One operator applied to a record, resolved or explicitly not."""

    procedure: str
    line: int
    operator: str
    left: str | None
    right: str
    left_type: str | None
    right_type: str | None
    #: The function called, only when it is certain.
    function: str | None = None
    #: Overloads that remain possible, only when it is not.
    candidates: tuple[str, ...] = ()
    reason: str | None = None
    #: What the statement does with the result: ``assignment``, ``condition``...
    role: str = "assignment"
    #: The variable assigned, as written, for an ``assignment``.
    target: str | None = None

    @property
    def resolved(self) -> bool:
        return self.function is not None

    @property
    def site(self) -> str:
        return f"{self.procedure}:{self.line}"


@dataclass(frozen=True)
class RecordAllocation:
    """An ``allocate`` or ``deallocate`` of a variable holding such records."""

    procedure: str
    line: int
    action: str
    variable: str


@dataclass(frozen=True)
class OperatorGap:
    """An operator that could not be looked at: neither intrinsic nor not."""

    procedure: str
    line: int
    reason: str


@dataclass
class OperatorFacts:
    interfaces: list[OperatorInterface] = field(default_factory=list)
    functions: dict[str, OperatorFunction] = field(default_factory=dict)
    types: dict[str, RecordType] = field(default_factory=dict)
    uses: list[OperatorUse] = field(default_factory=list)
    allocations: list[RecordAllocation] = field(default_factory=list)
    gaps: list[OperatorGap] = field(default_factory=list)

    def uses_of(self, function: str) -> list[OperatorUse]:
        wanted = function.strip().lower()
        return [use for use in self.uses if (use.function or "").lower() == wanted]

    def possible_uses_of(self, function: str) -> list[OperatorUse]:
        wanted = function.strip().lower()
        return [use for use in self.uses
                if wanted in (name.lower() for name in use.candidates)]

    def uses_in(self, procedure: str) -> list[OperatorUse]:
        wanted = procedure.strip().lower()
        return [use for use in self.uses if use.procedure.lower() == wanted]

    def interfaces_of(self, procedure: str) -> list[OperatorInterface]:
        wanted = procedure.strip().lower()
        return [item for item in self.interfaces if item.procedure.lower() == wanted]


# ------------------------------------------------------------- expressions


class ExpressionError(ValueError):
    """The text is not an expression this reads."""


@dataclass
class Node:
    """One node of a parsed expression.

    ``kind`` is ``number``, ``string``, ``logical``, ``reference``, ``binary``,
    ``unary``, ``group`` (parentheses) or ``opaque`` (an array constructor, a
    complex literal, an implied DO). ``parts`` of a reference pairs each name
    with its bracketed arguments, or ``None`` without brackets.
    """

    kind: str
    start: int
    end: int
    value: str = ""
    children: list["Node"] = field(default_factory=list)
    parts: list[tuple[str, list["Node"] | None]] = field(default_factory=list)


_SYMBOL = re.compile(r"\*\*|//|/\)|==|/=|<=|>=|\(/|=>|[-+*/<>=(),:%\[\]]")
_KIND_SUFFIX = re.compile(r"_\w+")
#: Lowest to highest. A defined ``.x.`` operator binds looser than all of
#: them when binary and tighter than all of them when unary.
_LEVELS: tuple[frozenset[str], ...] = (
    frozenset({".eqv.", ".neqv."}), frozenset({".or."}), frozenset({".and."}),
)
_RELATIONAL = {".eq.": "==", ".ne.": "/=", ".lt.": "<", ".le.": "<=", ".gt.": ">", ".ge.": ">=",
               "==": "==", "/=": "/=", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_INTRINSIC_DOTS = frozenset(_RELATIONAL) | {".and.", ".or.", ".not.", ".eqv.", ".neqv."}


#: An expression without any of these applies no operator at all.
_HAS_OPERATOR = re.compile(r"[-+*/<>]|==|\.[A-Za-z]+\.")


def canonical_operator(text: str) -> str:
    """One spelling per operator: ``.EQ.`` and ``==`` are the same one."""
    text = re.sub(r"\s+", "", text).lower()
    return _RELATIONAL.get(text, text)


_TOKEN = re.compile(
    rf"(?P<number>{_NUMBER.pattern})|(?P<name>[A-Za-z_]\w*)|(?P<string>['\"])"
    rf"|(?P<dot>\.[A-Za-z]+\.)|(?P<op>{_SYMBOL.pattern})")
_SPACE = re.compile(r"\s*")


def _tokens(text: str) -> list[tuple[str, str, int, int]]:
    found: list[tuple[str, str, int, int]] = []
    position = _SPACE.match(text).end()  # type: ignore[union-attr]
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None:
            raise ExpressionError(f"unexpected {text[position]!r}")
        kind, value, end = match.lastgroup or "", match.group(), match.end()
        if kind == "string":
            end = _skip_literal(text, position)
            value = text[position:end]
        elif kind == "dot":
            kind, value = "op", value.lower()
            if value in (".true.", ".false."):
                kind = "logical"
                suffix = _KIND_SUFFIX.match(text, end)
                end = suffix.end() if suffix else end
        found.append((kind, value, position, end))
        position = _SPACE.match(text, end).end()  # type: ignore[union-attr]
    return found


class _Parser:
    """Fortran's operator precedence. Overloading an operator never changes it."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens = _tokens(text)
        self.at = 0

    def _peek(self, ahead: int = 0) -> tuple[str, str]:
        index = self.at + ahead
        return self.tokens[index][:2] if index < len(self.tokens) else ("end", "")

    def _take(self, value: str | None = None) -> tuple[str, str, int, int]:
        if self.at >= len(self.tokens) or (value is not None and self.tokens[self.at][1] != value):
            raise ExpressionError(f"expected {value or 'more'} in {self.text!r}")
        self.at += 1
        return self.tokens[self.at - 1]

    def parse(self) -> Node:
        node = self._defined()
        if self.at != len(self.tokens):
            raise ExpressionError(f"unexpected {self._peek()[1]!r} in {self.text!r}")
        return node

    def _defined_operator(self) -> bool:
        kind, value = self._peek()
        return kind == "op" and value.startswith(".") and value not in _INTRINSIC_DOTS

    def _binary(self, below: Callable[[], Node], accepts: Callable[[str], bool]) -> Node:
        node = below()
        while self._peek()[0] == "op" and accepts(self._peek()[1]):
            operator = canonical_operator(self._take()[1])
            right = below()
            node = Node("binary", node.start, right.end, operator, [node, right])
        return node

    def _defined(self) -> Node:
        node = self._level(0)
        while self._defined_operator():
            operator = self._take()[1]
            right = self._level(0)
            node = Node("binary", node.start, right.end, operator, [node, right])
        return node

    def _level(self, level: int) -> Node:
        if level < len(_LEVELS):
            return self._binary(lambda: self._level(level + 1), lambda op: op in _LEVELS[level])
        if self._peek() == ("op", ".not."):
            _, operator, start, _ = self._take()
            operand = self._level(level)
            return Node("unary", start, operand.end, operator, [operand])
        return self._binary(self._concat, lambda op: op in _RELATIONAL)

    def _concat(self) -> Node:
        return self._binary(self._sum, lambda op: op == "//")

    def _sum(self) -> Node:
        if self._peek() in (("op", "+"), ("op", "-")):
            _, operator, start, _ = self._take()
            operand = self._product()
            node = Node("unary", start, operand.end, operator, [operand])
        else:
            node = self._product()
        while self._peek() in (("op", "+"), ("op", "-")):
            operator = self._take()[1]
            right = self._product()
            node = Node("binary", node.start, right.end, operator, [node, right])
        return node

    def _product(self) -> Node:
        return self._binary(self._power, lambda op: op in ("*", "/"))

    def _power(self) -> Node:
        base = self._factor()
        if self._peek() == ("op", "**"):
            self._take()
            right = self._power()  # right-associative
            return Node("binary", base.start, right.end, "**", [base, right])
        return base

    def _factor(self) -> Node:
        if self._defined_operator():
            _, operator, start, _ = self._take()
            operand = self._primary()
            return Node("unary", start, operand.end, operator, [operand])
        if self._peek() in (("op", "+"), ("op", "-")):  # `a * -b`, a common extension
            _, operator, start, _ = self._take()
            operand = self._factor()
            return Node("unary", start, operand.end, operator, [operand])
        return self._primary()

    def _primary(self) -> Node:
        kind, value = self._peek()
        if kind in ("number", "string", "logical"):
            _, value, start, end = self._take()
            return Node(kind, start, end, value)
        if (kind, value) in (("op", "("), ("op", "(/"), ("op", "[")):
            _, opening, start, _ = self._take()
            closing = {"(": ")", "(/": "/)", "[": "]"}[opening]
            items, plain = self._arguments(closing)
            end = self._take(closing)[3]
            if opening == "(" and plain and len(items) == 1:
                return Node("group", start, end, children=items)
            return Node("opaque", start, end, children=items)
        if kind == "name":
            return self._reference()
        raise ExpressionError(f"unexpected {value or 'end'!r} in {self.text!r}")

    def _arguments(self, closing: str) -> tuple[list[Node], bool]:
        """Comma-separated items, and whether they are plain expressions.

        ``i = 1, n`` of an implied DO, ``kw = x``, a section ``a:b:c`` and a
        bare ``:`` are read; a section becomes an ``opaque`` node valued ``:``.
        """
        items: list[Node] = []
        plain = True
        while self._peek()[1] != closing:
            if self._peek()[0] == "name" and self._peek(1) == ("op", "="):
                self._take()
                self._take("=")
                plain = False
            start = self.tokens[self.at][2] if self.at < len(self.tokens) else len(self.text)
            bounds: list[Node] = []
            section = False
            while self._peek()[1] not in (",", closing):
                if self._peek() == ("op", ":"):
                    self._take()
                    section = True
                    continue
                if bounds and not section:
                    raise ExpressionError(f"unexpected {self._peek()[1]!r} in {self.text!r}")
                bounds.append(self._defined())
            if section:
                items.append(Node("opaque", start, self.tokens[self.at - 1][3], ":", bounds))
                plain = False
            elif bounds:
                items.extend(bounds)
            else:
                raise ExpressionError(f"empty item in {self.text!r}")
            if self._peek()[1] == ",":
                self._take()
        return items, plain

    def _reference(self) -> Node:
        _, name, start, end = self._take()
        parts: list[tuple[str, list[Node] | None]] = []
        while True:
            arguments: list[Node] | None = None
            while self._peek() == ("op", "("):
                self._take()
                more, _ = self._arguments(")")
                end = self._take(")")[3]
                # `names(i)(1:3)`: the second bracket is a substring, which
                # changes neither type nor rank.
                arguments = more if arguments is None else arguments
            parts.append((name.lower(), arguments))
            if self._peek() != ("op", "%"):
                break
            self._take()
            if self._peek()[0] != "name":
                raise ExpressionError(f"no component after % in {self.text!r}")
            _, name, _, end = self._take()
        return Node("reference", start, end, parts=parts)


def parse_expression(text: str) -> Node:
    """Parse one Fortran expression, or raise :class:`ExpressionError`."""
    # `(/)` and `(/ 1, 2 /)`: `(/` is always an array constructor here.
    return _Parser(text).parse()


def statement_expressions(statement: str) -> list[tuple[str, str | None, str]]:
    """Every ``(role, assignment target, expression)`` one statement evaluates."""
    text = _CONSTRUCT_NAME.sub("", _LABEL.sub("", statement.strip()))
    if not text:
        return []
    assigned = _assignment(text)
    if assigned:
        target, operator, expression = assigned
        found: list[tuple[str, str | None, str]] = [("target", None, target)]
        if operator == "=" and expression:
            found.append(("assignment", target, expression))
        return found
    for pattern in (_IF, _WHERE):
        match = pattern.match(text)
        if match:
            close = _closing(text, match.end() - 1)
            if close is None:
                return []
            action = text[close + 1:].strip()
            rest = ([] if not action or action.lower().startswith("then") or action[0].isdigit()
                    else statement_expressions(action))
            return [("condition", None, text[match.end():close]), *rest]
    for pattern in (_DO_WHILE, _SELECT):
        match = pattern.match(text)
        if match:
            close = _closing(text, match.end() - 1)
            return [] if close is None else [("condition", None, text[match.end():close])]
    if _CASE.match(text):
        return []
    match = _DO_COUNTED.match(text)
    if match:
        return [("loop_bounds", None, part) for part in split_top_level(match.group(2))]
    match = _CALL.match(text)
    if match:
        opening = text.find("(", match.end())
        close = _closing(text, opening) if opening >= 0 else None
        if close is None:
            return []
        return [("call_argument", None, _KEYWORD.sub("", part, count=1))
                for part in split_top_level(text[opening + 1:close])]
    match = _IO.match(text)
    if match and match.group(1).lower() in ("write", "print"):
        rest = text[match.end():].strip()
        if rest.startswith("("):
            close = _closing(rest, 0)
            items = "" if close is None else rest[close + 1:].strip().lstrip(",")
        else:
            items = rest.partition(",")[2]
        return [("output", None, part) for part in split_top_level(items)]
    return []


# ------------------------------------------------------- types and visibility


@dataclass(frozen=True)
class _Type:
    """A declared type and rank. ``name`` is ``None`` when it is not known.

    ``real``, ``real(8)``, ``integer``... for an intrinsic type and
    ``module%type`` for a record.
    """

    name: str | None
    rank: int | None = 0
    why: str | None = None
    #: The value came from an operator on a record, so a further operator
    #: applied to it is a record question even though its type is not known.
    from_record: bool = False

    @property
    def record(self) -> bool:
        return self.name is not None and "%" in self.name

    @property
    def known(self) -> bool:
        return self.name is not None and self.rank is not None

    def label(self) -> str | None:
        if self.name is None:
            return None
        if self.rank is None:
            return f"{self.name} (rank not known)"
        return f"{self.name}({','.join(':' * self.rank)})" if self.rank else self.name


def _unknown(why: str, from_record: bool = False) -> _Type:
    return _Type(None, None, why, from_record)


@dataclass(frozen=True)
class _Variable:
    name: str
    vartype: str
    declaration: str
    #: Where its type name is looked up: a module's key, or a procedure's.
    owner: str


@dataclass(frozen=True)
class _Specific:
    """One overload, by the identity that makes two imports of it the same."""

    procedure: str
    scope: str
    conditional: bool = False


@dataclass
class _Table:
    """The names visible somewhere, each to every distinct thing it could be."""

    variables: dict[str, frozenset[_Variable]] = field(default_factory=dict)
    types: dict[str, frozenset[str]] = field(default_factory=dict)
    operators: dict[str, frozenset[_Specific]] = field(default_factory=dict)
    #: Names bound by ASSOCIATE or SELECT TYPE, whose type is not followed.
    rebound: frozenset[str] = frozenset()
    #: Names a separate DIMENSION statement shapes: type known, rank not.
    reshaped: frozenset[str] = frozenset()
    blocks: bool = False

    def merge(self, other: "_Table") -> None:
        for mine, theirs in ((self.variables, other.variables), (self.types, other.types),
                             (self.operators, other.operators)):
            for name, found in theirs.items():
                mine[name] = mine.get(name, frozenset()) | found  # type: ignore[operator]

    def hide(self, other: "_Table") -> None:
        """Names in ``other`` replace the host's; its operators extend them."""
        for name in other.variables.keys() | other.types.keys():
            self.variables.pop(name, None)
            self.types.pop(name, None)
        self.merge(other)


@dataclass
class _SourceModule:
    """What a module's own text adds to what the scanner reports."""

    private_default: bool = False
    private: set[str] = field(default_factory=set)
    public: set[str] = field(default_factory=set)


_MODULE = re.compile(r"^module\s+(?!procedure\b)([A-Za-z_]\w*)$", re.IGNORECASE)
_END_MODULE = re.compile(r"^end\s*module\b", re.IGNORECASE)
_HEADER = re.compile(
    r"^((?:[A-Za-z_]\w*(?:\s*\([^()]*\))?(?:\s*\*\s*\d+)?\s+)*?)(function|subroutine)\s+"
    r"([A-Za-z_]\w*)\s*(?:\(([^()]*)\))?(.*)$", re.IGNORECASE)
_RESULT = re.compile(r"\bresult\s*\(\s*([A-Za-z_]\w*)\s*\)", re.IGNORECASE)
_INTERFACE = re.compile(
    r"^(abstract\s+)?interface\b\s*(?:(operator|assignment)\s*\(\s*(.+?)\s*\)\s*)?(.*)$", re.IGNORECASE)
_END_INTERFACE = re.compile(r"^end\s*interface\b", re.IGNORECASE)
_SPECIFICS = re.compile(r"^(?:module\s+)?procedure\s*(?:::)?\s*(.+)$", re.IGNORECASE)
_ACCESS = re.compile(r"^(private|public)\b\s*(?:::)?\s*(.*)$", re.IGNORECASE)
_TYPE_OPEN = re.compile(r"^type\b(?!\s*\()(?:.*::)?\s*(?:,[^:]*::)?\s*([A-Za-z_]\w*)$", re.IGNORECASE)
_END_TYPE = re.compile(r"^end\s*type\b", re.IGNORECASE)
_BOUND_OPERATOR = re.compile(r"^generic\b.*(?:operator|assignment)\s*\(", re.IGNORECASE)
_ATTRIBUTE_ACCESS = re.compile(r"^[^:'\"]*,\s*(private|public)\b[^:]*::\s*(.*)$", re.IGNORECASE)
_CONDITIONAL = re.compile(r"^\s*#\s*(if|ifdef|ifndef|else|elif|endif)\b", re.IGNORECASE)
_REBIND = re.compile(r"^(?:[A-Za-z_]\w*\s*:\s*)?(?:associate|select\s+type|select\s+rank)\s*\((.*)\)$",
                     re.IGNORECASE)
_BLOCK = re.compile(r"^(?:[A-Za-z_]\w*\s*:\s*)?block$", re.IGNORECASE)
_DIMENSION = re.compile(r"^(?:dimension|allocatable|pointer)\b\s*(?:::)?\s*([A-Za-z_]\w*.*)$", re.IGNORECASE)
_DECLARATION = re.compile(
    r"^(?:use|implicit|integer|real|double\s*precision|complex|logical|character|type|class|external"
    r"|intrinsic|parameter|dimension|allocatable|pointer|target|save|data|format|include|import"
    r"|procedure|private|public|optional|intent|common|equivalence|namelist)\b", re.IGNORECASE)
_DERIVED = re.compile(r"^\s*(type|class)\s*\(\s*([A-Za-z_]\w*|\*)", re.IGNORECASE)
_NUMERIC = re.compile(
    r"^\s*(integer|real|double\s*precision|complex|logical|character)\b\s*"
    r"(?:\*\s*(\d+)|\(\s*(?:kind\s*=\s*)?([^(),]*)\))?", re.IGNORECASE)
_DIMENSION_ATTRIBUTE = re.compile(r"\bdimension\s*\(", re.IGNORECASE)


_STAR_KIND = re.compile(r"^(integer|real|complex|logical)\s*\*\s*(\d+)", re.IGNORECASE)


def _generic_name(text: str) -> str:
    """``operator ( + )`` -> ``operator(+)``, with one spelling per operator."""
    compact = re.sub(r"\s+", "", text).lower()
    match = re.fullmatch(r"(operator|assignment)\((.+)\)", compact)
    return f"{match.group(1)}({canonical_operator(match.group(2))})" if match else compact


def _operator_of(kind: str, symbol: str) -> str:
    return "=" if kind.lower() == "assignment" else canonical_operator(symbol)


def _intrinsic_type(text: str) -> str | None:
    """``real``, ``real(8)``... or ``None`` for a kind only a compiler knows."""
    match = _NUMERIC.match(text)
    if match is None:
        return None
    base = re.sub(r"\s+", "", match.group(1).lower())
    if base == "doubleprecision":
        return "real(8)"
    if base == "character":
        return "character"
    kind = (match.group(2) or match.group(3) or "").strip()
    if not kind or kind == "4":
        return base
    return f"{base}({kind})" if kind.isdigit() else None


def _declared_rank(name: str, declaration: str) -> int | None:
    attributes, separator, entity = declaration.partition("::")
    if not separator:
        attributes, entity = "", declaration
    own = re.search(rf"\b{re.escape(name)}\s*\(", entity, re.IGNORECASE)
    dimension = _DIMENSION_ATTRIBUTE.search(attributes)
    text, match = (entity, own) if own else (attributes, dimension)
    if match is None:
        return 0
    close = _closing(text, match.end() - 1)
    bounds = "" if close is None else text[match.end():close]
    return None if not bounds or ".." in bounds else len(split_top_level(bounds))


#: Elemental numeric intrinsics whose result has the type of their arguments.
_SAME_TYPE = frozenset(
    "abs max min mod modulo sign sqrt exp log log10 sin cos tan asin acos atan atan2 sinh cosh tanh "
    "dim aint anint erf erfc gamma".split())
_RESULT_TYPE = {
    **dict.fromkeys(("amax1", "amin1", "amax0", "amin0", "alog", "alog10", "amod", "float", "sngl"), "real"),
    **dict.fromkeys(("dble", "dfloat", "dmax1", "dmin1", "dexp", "dlog", "dsqrt", "dabs"), "real(8)"),
    **dict.fromkeys(("max0", "min0", "ifix", "iabs"), "integer"),
    **dict.fromkeys(("trim", "adjustl", "adjustr", "char", "achar", "repeat"), "character"),
}
_NEEDS_NO_KIND = {"real": "real", "int": "integer", "nint": "integer", "floor": "integer", "ceiling": "integer"}
_SCALAR_INTEGER = frozenset({"len", "len_trim", "index", "ichar", "iachar", "scan", "verify"})


class _Analyzer:
    """Types expressions and picks overloads, from one scanned project."""

    def __init__(self, project: Any, files: dict[str, Path]) -> None:
        self.project = project
        self.facts = OperatorFacts()
        self.modules = {module.name.lower(): module for module in project.modules if module.name}
        self.procedures = {proc.name.lower(): proc for proc in project.procedures}
        self.types = {f"{(item.module or '').lower()}%{item.name.lower()}": item for item in project.types}
        self.sources: dict[str, _SourceModule] = {}
        self.own_operators: dict[str, dict[str, set[_Specific]]] = {}
        self.statements: dict[str, list[LogicalStatement]] = {}
        self.headers: dict[str, tuple[str, str | None]] = {}
        #: Types with type-bound operators, which this does not resolve.
        self.bound: set[str] = set()
        #: Declarations as written, by scope. The scanner drops the ``*8`` of
        #: ``real*8 :: x`` and all of ``real(8) :: x``; either would type a
        #: name wrongly, the second by leaving an outer ``x`` in view.
        self.declared: dict[str, dict[str, _Variable]] = {}
        self._tables: dict[str, _Table] = {}
        self._exports: dict[str, _Table] = {}
        self._signatures: dict[_Specific, tuple[list[_Type], _Type, bool] | str] = {}
        self._used_types: set[str] = set()
        self._variable_types: dict[_Variable, _Type] = {}
        self._components: dict[tuple[str, str], _Type] = {}
        self._owner = ""
        for relative, path in sorted(files.items()):
            self._read_file(relative, path)

    # -- source text the scanner does not report --------------------------

    def _read_file(self, relative: str, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        conditional: list[tuple[int, int]] = []
        opened: list[int] = []
        for number, line in enumerate(lines, start=1):
            match = _CONDITIONAL.match(line)
            if match and match.group(1).lower().startswith("if"):
                opened.append(number)
            elif match and match.group(1).lower() == "endif" and opened:
                conditional.append((opened.pop(), number))
        conditional.extend((number, len(lines)) for number in opened)
        spans = sorted(
            ((proc.location.line, proc.location.end_line or proc.location.line, proc.name.lower())
             for proc in self.project.procedures if proc.location.path.replace("\\", "/") == relative),
            key=lambda span: (span[0], -span[1]))
        module: str | None = None
        interface: tuple[str | None, int] | None = None
        type_name: str | None = None
        for item in logical_statement_spans(
                "\n".join("" if line.lstrip().startswith("#") else line for line in lines)):
            statement = _LABEL.sub("", item.text)
            owner = None
            for start, end, name in spans:
                if start <= item.line <= end:
                    owner = name
            if match := _MODULE.match(statement):
                module = match.group(1).lower()
                self.sources[module] = _SourceModule()
                continue
            if _END_MODULE.match(statement):
                module = None
                continue
            if interface is not None:
                operator, line = interface
                if _END_INTERFACE.match(statement):
                    interface = None
                elif operator and (match := _SPECIFICS.match(statement)):
                    for name in split_top_level(match.group(1)):
                        self._specific(operator, name, owner or module or "", relative, line, any(
                            first <= item.line <= last for first, last in conditional))
                elif operator and (match := _HEADER.match(statement)):
                    # An explicit interface body: an external function whose
                    # own text is elsewhere, so it is kept and never matched.
                    self._specific(operator, match.group(3), owner or module or "", relative, line, False)
                continue
            if type_name is not None:
                if _END_TYPE.match(statement):
                    type_name = None
                elif _BOUND_OPERATOR.match(statement):
                    self.bound.add(f"{module or ''}%{type_name}")
                else:
                    self._declare(f"{module or ''}%{type_name}", statement)
                continue
            if match := _INTERFACE.match(statement):
                kind = match.group(2)
                interface = (_operator_of(kind, match.group(3)) if kind else None, item.line)
                continue
            if match := _TYPE_OPEN.match(statement):
                type_name = match.group(1).lower()
                if module and owner is None:
                    self._attribute_access(module, statement)
                continue
            if owner is not None:
                header = _HEADER.match(statement)
                if header and header.group(3).lower() == owner and owner not in self.headers:
                    result = _RESULT.search(header.group(5) or "")
                    self.headers[owner] = (header.group(1), result.group(1).lower() if result else None)
                else:
                    self.statements.setdefault(owner, []).append(replace(item, text=statement))
                    self._declare(f"procedure:{owner}", statement)
                continue
            if module is None:
                continue
            self._declare(module, statement)
            if match := _ACCESS.match(statement):
                source = self.sources[module]
                names = {_generic_name(name) for name in split_top_level(match.group(2))}
                if match.group(1).lower() == "public":
                    source.public |= names
                elif names:
                    source.private |= names
                else:
                    source.private_default = True
            else:
                self._attribute_access(module, statement)

    def _declare(self, scope: str, statement: str) -> None:
        head = _NUMERIC.match(statement)
        if head is None:
            return
        kind = _STAR_KIND.sub(r"\1(\2)", head.group().strip())
        attributes, separator, entities = statement[head.end():].partition("::")
        if not separator:
            attributes, entities = "", attributes
        for part in map(str.strip, split_top_level(entities)):
            if match := _NAME.match(part):
                name = match.group().lower()
                self.declared.setdefault(scope, {})[name] = _Variable(
                    name, kind, f"{kind}{attributes.rstrip()} :: {part}", scope)

    def _attribute_access(self, module: str, statement: str) -> None:
        match = _ATTRIBUTE_ACCESS.match(statement)
        if match:
            names = {found.group().lower() for part in split_top_level(match.group(2))
                     if (found := _NAME.match(part))}
            access = self.sources[module]
            (access.private if match.group(1).lower() == "private" else access.public).update(names)

    def _specific(self, operator: str, name: str, scope: str, file: str, line: int,
                  conditional: bool) -> None:
        name = name.strip()
        self.facts.interfaces.append(OperatorInterface(operator, name, scope, file, line))
        self.own_operators.setdefault(scope, {}).setdefault(operator, set()).add(
            _Specific(name.lower(), scope, conditional))

    # -- visibility -------------------------------------------------------

    def _import(self, use: Any) -> _Table:
        """What one ``use`` statement makes visible, ``only`` and renames applied."""
        available = self._module_exports(use.module.lower())
        renamed: dict[str, str] = {}
        plain: set[str] = set()
        only = list(getattr(use, "only", None) or ())
        for item in only + list(getattr(use, "renames", None) or ()):
            local, arrow, remote = item.partition("=>")
            if arrow:
                renamed[_generic_name(local)] = _generic_name(remote)
            else:
                plain.add(_generic_name(local))
        found = _Table()
        # `use m, only :` with an empty list also lands here, importing all;
        # the scanner does not tell the two apart, and that only adds names.
        limited = bool(only)
        moved = set(renamed.values())
        for mine, theirs in ((found.variables, available.variables), (found.types, available.types)):
            for name, items in theirs.items():
                if (name in plain) if limited else (name not in moved):
                    mine[name] = items  # type: ignore[assignment]
            for local, remote in renamed.items():
                if remote in theirs:
                    mine[local] = theirs[remote]  # type: ignore[assignment]
        for operator, specifics in available.operators.items():
            generic = "assignment(=)" if operator == "=" else f"operator({operator})"
            if (generic in plain) if limited else (generic not in moved):
                found.operators[operator] = specifics
        return found

    def _module_table(self, name: str, active: tuple[str, ...] = ()) -> _Table:
        if name in self._tables:
            return self._tables[name]
        table = _Table()
        module = self.modules.get(name)
        if module is None or name in active:
            return table
        for use in module.uses:
            self._module_exports(use.module.lower(), (*active, name))
            table.merge(self._import(use))
        own = _Table(
            variables=self._variables(module.variables, name),
            types={item.name.lower(): frozenset({key}) for key, item in self.types.items()
                   if (item.module or "").lower() == name},
            operators={op: frozenset(items) for op, items in self.own_operators.get(name, {}).items()})
        table.hide(own)
        self._tables[name] = table
        return table

    def _module_exports(self, name: str, active: tuple[str, ...] = ()) -> _Table:
        if name in self._exports:
            return self._exports[name]
        table = self._module_table(name, active)
        access = self.sources.get(name, _SourceModule())

        def exported(item: str) -> bool:
            if item in access.private:
                return False
            return item in access.public or not access.private_default

        found = _Table(
            variables={key: value for key, value in table.variables.items() if exported(key)},
            types={key: value for key, value in table.types.items() if exported(key)},
            operators={key: value for key, value in table.operators.items()
                       if exported("assignment(=)" if key == "=" else f"operator({key})")})
        if name not in active:
            self._exports[name] = found
        return found

    def _variable(self, item: Any, owner: str, scope: str | None = None) -> _Variable:
        declared = self.declared.get(scope or owner, {}).get(item.name.lower())
        if declared is not None:
            return replace(declared, owner=owner)
        return _Variable(item.name.lower(), item.vartype or "", item.declaration or "", owner)

    def _variables(self, items: Any, owner: str) -> dict[str, frozenset[_Variable]]:
        """A scope's own variables, with those the scanner does not report."""
        found = {name: frozenset({item}) for name, item in self.declared.get(owner, {}).items()}
        found.update((item.name.lower(), frozenset({self._variable(item, owner)})) for item in items if item.name)
        return found

    def _procedure_table(self, name: str, depth: int = 0) -> _Table:
        key = f"procedure:{name}"
        if key in self._tables:
            return self._tables[key]
        proc = self.procedures[name]
        table = _Table()
        parent = (proc.parent or "").lower()
        if parent in self.procedures and parent != name and depth < 8:
            table.merge(self._procedure_table(parent, depth + 1))
        elif proc.module:
            table.merge(self._module_table(proc.module.lower()))
        imported = _Table()
        for use in proc.uses:
            imported.merge(self._import(use))
        table.hide(imported)
        own = _Table(
            variables=self._variables(proc.variables, key),
            operators={op: frozenset(items) for op, items in self.own_operators.get(name, {}).items()})
        table.hide(own)
        rebound: set[str] = set(table.rebound)
        reshaped: set[str] = set(table.reshaped)
        for item in self.statements.get(name, ()):
            if match := _REBIND.match(item.text):
                rebound.update(part.partition("=>")[0].strip().lower()
                               for part in split_top_level(match.group(1)) if "=>" in part)
            elif match := _DIMENSION.match(item.text):
                reshaped.update(found.group().lower() for part in split_top_level(match.group(1))
                                if (found := _NAME.match(part)))
            elif _BLOCK.match(item.text):
                table.blocks = True
        table.rebound, table.reshaped = frozenset(rebound), frozenset(reshaped)
        self._tables[key] = table
        return table

    def _table(self, owner: str) -> _Table:
        return (self._procedure_table(owner.partition(":")[2]) if owner.startswith("procedure:")
                else self._module_table(owner))

    # -- types ------------------------------------------------------------

    def _named_type(self, vartype: str, declaration: str, owner: str) -> tuple[str | None, str | None]:
        """The type a declaration names, seen from where it is written."""
        derived = _DERIVED.match(vartype)
        if derived is None:
            found = _intrinsic_type(declaration) or _intrinsic_type(vartype)
            if _NUMERIC.match(declaration) and _intrinsic_type(declaration) is None:
                found = None
            return found, None if found else f"the kind of `{declaration.strip()}` is not known"
        if derived.group(1).lower() == "class":
            return None, "a polymorphic (class) operand is not resolved"
        name = derived.group(2).lower()
        candidates = self._table(owner).types.get(name, frozenset())
        if len(candidates) == 1:
            return next(iter(candidates)), None
        if candidates:
            modules = ", ".join(sorted(key.partition("%")[0] for key in candidates))
            return None, f"type {name} is visible from several modules ({modules})"
        return None, f"type {name} is not in the indexed source visible here"

    def _variable_type(self, variable: _Variable) -> _Type:
        if variable not in self._variable_types:
            self._variable_types[variable] = self._read_variable_type(variable)
        return self._variable_types[variable]

    def _read_variable_type(self, variable: _Variable) -> _Type:
        name, why = self._named_type(variable.vartype, variable.declaration, variable.owner)
        rank = _declared_rank(variable.name, variable.declaration)
        if name is None:
            return _unknown(why or f"the type of {variable.name} is not known")
        return _Type(name, rank, None if rank is not None else f"the rank of {variable.name} is not known")

    def _component(self, record: str, name: str) -> _Type:
        key = (record, name)
        if key not in self._components:
            self._components[key] = self._read_component(record, name)
        return self._components[key]

    def _read_component(self, record: str, name: str) -> _Type:
        item = self.types.get(record)
        owner = record.partition("%")[0]
        for _ in range(8):
            if item is None:
                break
            for component in item.components:
                if component.name.lower() == name:
                    return self._variable_type(self._variable(component, owner, record))
            parent = (item.parent or "").lower()
            keys = self._table(owner).types.get(parent, frozenset()) if parent else frozenset()
            key = next(iter(keys)) if len(keys) == 1 else ""
            item, owner = self.types.get(key), key.partition("%")[0]
        return _unknown(f"{record} has no indexed component {name}")

    def _subscripted(self, base: _Type, arguments: list[Node] | None, table: _Table) -> _Type:
        if arguments is None:
            return base
        ranks: list[int | None] = []
        for node in arguments:
            if node.kind == "opaque" and node.value == ":":
                for bound in node.children:
                    self._evaluate(bound, table)
                ranks.append(1)
            else:
                ranks.append(self._evaluate(node, table).rank)
        if base.name == "character" and base.rank == 0:
            return base  # a substring
        if base.name is None or base.rank is None:
            return base
        if len(ranks) != base.rank:
            return _unknown("the number of subscripts does not match the declaration")
        if None in ranks:
            return _Type(base.name, None, "the rank of a subscript is not known", base.from_record)
        return _Type(base.name, sum(rank for rank in ranks if rank is not None))

    def _reference(self, node: Node, table: _Table) -> _Type:
        (name, arguments), *rest = node.parts
        if name in table.rebound:
            for _, items in node.parts:
                self._subscripted(_unknown(""), items, table)
            return _unknown(f"{name} is bound by an ASSOCIATE or SELECT construct, which is not followed")
        found = table.variables.get(name, frozenset())
        if not found:
            current = self._function(name, arguments, table)
        elif len(found) > 1:
            modules = ", ".join(sorted({item.owner for item in found}))
            self._subscripted(_unknown(""), arguments, table)
            current = _unknown(f"{name} is visible from several modules ({modules})")
        else:
            current = self._variable_type(next(iter(found)))
            if name in table.reshaped:
                self._subscripted(_unknown(""), arguments, table)
                current = _Type(current.name, None, f"{name} is dimensioned by a separate statement")
            elif arguments is not None and current.rank == 0 and not current.record \
                    and current.name not in (None, "character"):
                # `real :: f` then `f(x)`: a function's result, not an element.
                for argument in arguments:
                    self._evaluate(argument, table)
            else:
                current = self._subscripted(current, arguments, table)
        for name, arguments in rest:
            if current.record:
                inner = self._component(current.name or "", name)
                inner = self._subscripted(inner, arguments, table)
                if inner.rank and current.rank:
                    inner = _unknown(f"{name} is an array inside an array")
                elif inner.rank is not None and current.rank is not None:
                    inner = replace(inner, rank=inner.rank + current.rank)
                elif inner.name is not None:
                    inner = replace(inner, rank=None, why=inner.why or current.why)
                current = inner
            else:
                self._subscripted(_unknown(""), arguments, table)
                if current.name is not None:
                    current = _unknown(f"component {name} of something that is not a record")
        return current

    def _function(self, name: str, arguments: list[Node] | None, table: _Table) -> _Type:
        if arguments is None:
            return _unknown(f"{name} is not declared in the indexed source visible here")
        types = [self._evaluate(argument, table) for argument in arguments]
        if name in table.types:
            keys = table.types[name]
            return (_Type(next(iter(keys)), 0) if len(keys) == 1
                    else _unknown(f"type {name} is visible from several modules"))
        if name in self.procedures:
            return self._result(name)
        first = types[0] if types else _unknown("")
        if name in _SAME_TYPE and types and all(item.known and item.name == first.name for item in types):
            return _Type(first.name, max(item.rank or 0 for item in types))
        if name in _RESULT_TYPE and types:
            ranks = [item.rank for item in types]
            return _Type(_RESULT_TYPE[name], None if None in ranks else max(rank or 0 for rank in ranks),
                         f"the rank of {name}'s argument is not known")
        if name in _NEEDS_NO_KIND and types and all(item.kind == "number" for item in arguments[1:]):
            kind = _intrinsic_type(f"{_NEEDS_NO_KIND[name]}({arguments[1].value})" if len(types) > 1
                                   else _NEEDS_NO_KIND[name])
            return _Type(kind, first.rank, first.why)
        if name in _SCALAR_INTEGER:
            return _Type("integer", first.rank, first.why)
        if name in ("sum", "maxval", "minval", "product") and len(types) == 1 and first.known:
            return _Type(first.name, 0)
        if name == "size":
            return _Type("integer", 0)
        return _unknown(f"the result type of {name} is not known")

    def _result(self, name: str) -> _Type:
        proc = self.procedures[name]
        if proc.kind != "function":
            return _unknown(f"{name} is not a function")
        prefix, result = self.headers.get(name, ("", None))
        table = self._procedure_table(name)
        found = table.variables.get(result or name, frozenset())
        own = next((item for item in found if item.owner == f"procedure:{name}"), None)
        if own is not None:
            return self._variable_type(own)
        prefix = re.sub(r"\b(?:pure|impure|elemental|recursive|module)\b", "", prefix, flags=re.IGNORECASE).strip()
        if prefix:
            type_name, why = self._named_type(prefix, prefix, f"procedure:{name}")
            return _Type(type_name, 0) if type_name else _unknown(why or "")
        return _unknown(f"the result type of {name} is not declared")

    # -- overloads --------------------------------------------------------

    def _signature(self, specific: _Specific) -> tuple[list[_Type], _Type, bool] | str:
        """An overload's argument types, result and whether it is elemental.

        A string says why it cannot be matched.
        """
        if specific not in self._signatures:
            self._signatures[specific] = self._read_signature(specific)
        return self._signatures[specific]

    def _read_signature(self, specific: _Specific) -> tuple[list[_Type], _Type, bool] | str:
        proc = self.procedures.get(specific.procedure)
        if proc is None:
            return f"{specific.procedure} is not in the indexed source"
        if specific.conditional:
            return f"{specific.procedure} is bound under conditional compilation"
        table = self._procedure_table(specific.procedure)
        arguments: list[_Type] = []
        for name in proc.args:
            found = table.variables.get(name.lower(), frozenset())
            own = next((item for item in found if item.owner == f"procedure:{specific.procedure}"), None)
            if own is None:
                return f"argument {name} of {proc.name} is not declared"
            if re.search(r"\boptional\b", own.declaration.partition("::")[0], re.IGNORECASE):
                return f"argument {name} of {proc.name} is optional"
            kind = self._variable_type(own)
            if not kind.known:
                return f"argument {name} of {proc.name}: {kind.why}"
            arguments.append(kind)
        elemental = bool(re.search(r"\belemental\b", self.headers.get(specific.procedure, ("", None))[0],
                                   re.IGNORECASE))
        if proc.kind != "function":
            return arguments, _unknown("a subroutine returns nothing"), elemental
        return arguments, self._result(specific.procedure), elemental

    def _apply(self, operator: str, operands: list[_Type], table: _Table,
               ) -> tuple[_Specific | None, tuple[str, ...], str | None, _Type]:
        """Pick the overload for these operands: ``(chosen, possible, reason, result)``."""
        visible = sorted(table.operators.get(operator, frozenset()),
                         key=lambda item: (item.procedure, item.scope))
        exact: list[_Specific] = []
        possible: list[_Specific] = []
        opaque: list[str] = []
        for specific in visible:
            signature = self._signature(specific)
            if isinstance(signature, str):
                opaque.append(signature)
                possible.append(specific)
                continue
            arguments, _, elemental = signature
            if len(arguments) != len(operands):
                continue
            if all(actual.name == dummy.name and (actual.rank == dummy.rank or (elemental and actual.rank is not None))
                   for actual, dummy in zip(operands, arguments)):
                exact.append(specific)
            if all(actual.name in (None, dummy.name)
                   and (elemental or actual.rank is None or actual.rank == dummy.rank)
                   for actual, dummy in zip(operands, arguments)):
                possible.append(specific)
        names = tuple(dict.fromkeys(self._spelled(item.procedure) for item in possible))
        # Two modules can bind the same function; it is one function.
        chosen = {item.procedure for item in exact}
        reason: str | None = None
        bound = sorted({item.name for item in operands if item.name in self.bound})
        unknown = next((item for item in operands if not item.known), None)
        if table.blocks:
            reason = "the procedure has a BLOCK construct, which may redeclare names"
        elif bound:
            reason = f"{bound[0]} has type-bound operators, which are not resolved"
        elif unknown is not None:
            reason = unknown.why or "the type of an operand is not known"
        elif len(chosen) > 1:
            reason = "more than one visible overload accepts these operands"
        elif not chosen:
            labels = " and ".join(item.label() or "?" for item in operands)
            reason = (f"no visible overload accepts {labels}" if visible
                      else f"no interface for operator ({operator}) is visible here")
            if opaque:
                reason += f"; not checked: {'; '.join(opaque)}"
        if reason is not None:
            return None, names, reason, _unknown("the result of an unresolved operator", True)
        signature = self._signature(exact[0])
        assert not isinstance(signature, str)
        _, result, elemental = signature
        if elemental and result.known:
            result = replace(result, rank=max(item.rank or 0 for item in operands))
        return exact[0], (), None, replace(result, from_record=True)

    def _spelled(self, name: str) -> str:
        proc = self.procedures.get(name)
        return proc.name if proc else name

    def _operate(self, node: Node, operands: list[_Type], table: _Table) -> _Type:
        operator = node.value
        defined = operator.startswith(".") and operator not in _INTRINSIC_DOTS
        if not defined and not any(item.record or item.from_record for item in operands):
            for item in operands:
                if item.name is None:
                    # Not known to be a record and not known not to be.
                    if operator in table.operators:
                        self.facts.gaps.append(OperatorGap(self._owner, self._line, item.why or "unknown operand"))
                    return _unknown(item.why or "")
            return self._intrinsic(operator, operands)
        chosen, possible, reason, result = self._apply(operator, operands, table)
        texts = [self._text[child.start:child.end].strip() for child in node.children]
        self.facts.uses.append(OperatorUse(
            procedure=self._owner, line=self._line, operator=operator,
            left=texts[0] if len(texts) == 2 else None, right=texts[-1],
            left_type=operands[0].label() if len(texts) == 2 else None,
            right_type=operands[-1].label(),
            function=self._spelled(chosen.procedure) if chosen else None,
            candidates=possible, reason=reason, role=self._role, target=self._target))
        self._used_types.update(item.name for item in operands if item.record and item.name)
        return result

    @staticmethod
    def _intrinsic(operator: str, operands: list[_Type]) -> _Type:
        """The result of arithmetic on numbers, which no function performs."""
        ranks = [item.rank for item in operands]
        rank = None if None in ranks else max(value or 0 for value in ranks)
        if operator in _RELATIONAL or operator in _INTRINSIC_DOTS:
            return _Type("logical", rank, "the rank of an operand is not known")
        names = [item.name or "" for item in operands]
        bases = [name.partition("(")[0] for name in names]
        chosen: str | None = names[0]
        for name, base in zip(names[1:], bases[1:]):
            current = (chosen or "").partition("(")[0]
            if name == chosen or base == "integer" and current in ("real", "complex"):
                continue
            if current == "integer" and base in ("real", "complex"):
                chosen = name
            elif {chosen, name} == {"real", "real(8)"}:
                chosen = "real(8)"
            else:
                chosen = None
                break
        why = "the type of a mixed-kind expression is not worked out"
        return _Type(chosen, rank, "the rank of an operand is not known") if chosen else _unknown(why)

    def _evaluate(self, node: Node, table: _Table) -> _Type:
        if node.kind == "number":
            text = node.value.lower()
            if "_" in text:
                return _unknown(f"the kind of {node.value} is not known")
            if "d" in text:
                return _Type("real(8)")
            return _Type("real" if "." in text or "e" in text else "integer")
        if node.kind == "string":
            return _Type("character")
        if node.kind == "logical":
            return _Type("logical")
        if node.kind == "group":
            return self._evaluate(node.children[0], table)
        if node.kind == "reference":
            return self._reference(node, table)
        if node.kind in ("binary", "unary"):
            return self._operate(node, [self._evaluate(child, table) for child in node.children], table)
        for child in node.children:
            self._evaluate(child, table)
        return _unknown("an array constructor or implied DO is not typed")

    # -- the whole project ------------------------------------------------

    def _statement(self, item: LogicalStatement, table: _Table) -> None:
        self._line = item.line
        for role, target, text in statement_expressions(item.text):
            self._role, self._target, self._text = role, target, text
            if not (_HAS_OPERATOR.search(text) or table.operators.get("=")):
                continue
            try:
                node = parse_expression(text)
            except ExpressionError as exc:
                self.facts.gaps.append(OperatorGap(self._owner, item.line, f"not parsed: {exc}"))
                continue
            value = self._evaluate(node, table)
            if role != "assignment" or not table.operators.get("="):
                continue
            # A defined assignment turns `a = b` itself into a call.
            left = self._quiet(target or "", table)
            if left.record or value.record:
                chosen, possible, reason, _ = self._apply("=", [left, value], table)
                if chosen or possible:
                    self.facts.uses.append(OperatorUse(
                        procedure=self._owner, line=item.line, operator="=", left=target, right=text,
                        left_type=left.label(), right_type=value.label(),
                        function=self._spelled(chosen.procedure) if chosen else None,
                        candidates=possible, reason=reason, role=role, target=target))

    def _quiet(self, text: str, table: _Table) -> _Type:
        """A designator's type, without recording what its subscripts do."""
        kept, gaps = len(self.facts.uses), len(self.facts.gaps)
        try:
            return self._evaluate(parse_expression(text), table)
        except ExpressionError:
            return _unknown("not parsed")
        finally:
            del self.facts.uses[kept:]
            del self.facts.gaps[gaps:]

    def _allocations(self, name: str, table: _Table) -> Iterator[tuple[RecordAllocation, str]]:
        for item in self.statements.get(name, ()):
            text = item.text
            guarded = _IF.match(text)
            if guarded:
                close = _closing(text, guarded.end() - 1)
                text = text[close + 1:].strip() if close is not None else ""
            match = _ALLOCATE.match(text) or re.match(r"^deallocate\s*\(", text, re.IGNORECASE)
            close = _closing(text, match.end() - 1) if match else None
            if match is None or close is None:
                continue
            action = "deallocate" if text.lower().startswith("deallocate") else "allocate"
            for part in split_top_level(text[match.end():close]):
                if _KEYWORD.match(part) or "::" in part:
                    continue
                kind = self._quiet(part, table)
                if kind.record and kind.name:
                    path = re.sub(r"\s+", "", part).lower()
                    yield RecordAllocation(self._spelled(name), item.line, action, path), kind.name

    def run(self) -> OperatorFacts:
        for interface in self.facts.interfaces:
            self._describe(interface.procedure.lower())
        allocations: list[tuple[RecordAllocation, str]] = []
        for name in sorted(self.procedures):
            self._owner = self.procedures[name].name
            table = self._procedure_table(name)
            for item in self.statements.get(name, ()):
                if _DECLARATION.match(item.text) and not _assignment(item.text):
                    continue
                self._statement(item, table)
            allocations.extend(self._allocations(name, table))
        for key in sorted(self._used_types):
            self._keep_type(key)
        self.facts.allocations = [item for item, key in allocations if key in self.facts.types]
        self.facts.interfaces.sort(key=lambda item: (item.file, item.line, item.procedure))
        self.facts.uses.sort(key=lambda item: (item.procedure.lower(), item.line))
        return self.facts

    def _keep_type(self, key: str | None) -> None:
        item = self.types.get(key or "")
        if item is None or key in self.facts.types:
            return
        self.facts.types[key or ""] = RecordType(
            name=item.name, module=item.module or "", file=item.location.path.replace("\\", "/"),
            components=[RecordComponent(part.name, part.location.line, part.initial)
                        for part in item.components])

    def _describe(self, name: str) -> None:
        proc = self.procedures.get(name)
        if proc is None or name in self.facts.functions:
            return
        signature = self._read_signature(_Specific(name, ""))
        types, result = (signature[0], signature[1]) if not isinstance(signature, str) else ([], _unknown(""))
        self.facts.functions[name] = OperatorFunction(
            name=proc.name, module=proc.module, file=proc.location.path.replace("\\", "/"),
            line=proc.location.line, end_line=proc.location.end_line or proc.location.line,
            arguments=[(argument.lower(), types[position].label() or "" if position < len(types) else "")
                       for position, argument in enumerate(proc.args)],
            result=(self.headers.get(name, ("", None))[1] or name) if proc.kind == "function" else None,
            result_type=result.name,
            body=[(item.line, item.text) for item in self.statements.get(name, ())
                  if not (_DECLARATION.match(item.text) and not _assignment(item.text))
                  and not re.match(r"^end\s*(?:function|subroutine)?\b(?!\s*(?:if|do|select))", item.text, re.IGNORECASE)],
            unsupported=signature if isinstance(signature, str) else None)
        self._keep_type(result.name)
        for item in types:
            self._keep_type(item.name)


def operator_facts(project: Any, files: dict[str, Path]) -> OperatorFacts:
    """Every overloaded operator in a scanned project, and where each is used.

    ``files`` maps each scanned file's path under the source root to the file.
    """
    return _Analyzer(project, files).run()
