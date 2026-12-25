"""What one assignment computes its target from, term by term.

``hnb_m(j) = hnb_m(j) + hnb_d(j)`` adds two records. Asked about ``denit`` it
means ``hnb_m(j)%denit + hnb_d(j)%denit``, but only because the function behind
that ``+`` says so. :class:`Terms` reads the statement with the parser in
:mod:`tamandua.index.operators`, replaces each record operator by what
:func:`~tamandua.index.operator_effects.function_effects` shows its function does
to the field, and leaves a list of signed :class:`Part`.

A part it cannot read carries a ``problem``. Nothing is guessed from a name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from tamandua.index.follow import names_in
from tamandua.index.names import ARGUMENT, LOCAL, MODULE_VARIABLE, PROCEDURE, UNDECLARED
from tamandua.index.operator_effects import FunctionEffects, function_effects
from tamandua.index.operators import ExpressionError, Node, OperatorUse, parse_expression
from tamandua.index.pinned import PinnedSource, Scope, Unverifiable
from tamandua.index.reads import _IF, _LABEL, _assignment, _closing

VARIABLES = (MODULE_VARIABLE, LOCAL, ARGUMENT)
_EXTREMUM = re.compile(r"[ad]?(?:max|min)[01]?\Z")
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[ed][+-]?\d+)?(?:_\w+)?\Z", re.IGNORECASE)
#: Operator functions inside operator functions, at most this deep.
MAX_INLINE = 6

#: Stands for a subscript that is not known. No source spells it.
ANY = "any_element"

#: ``(component, subscripts as written)``. ``None``: written without brackets.
Element = tuple[tuple[str, "tuple[str, ...] | None"], ...]


def squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def spell(element: Element) -> str:
    return "%".join(name + ("" if subs is None else f"({','.join(subs)})") for name, subs in element)


def path_of(element: Element) -> str:
    return "%".join(name for name, _ in element)


def number(text: str | None) -> float | None:
    text = squeeze(text or "")
    if not _NUMBER.match(text):
        return None
    return float(re.sub(r"_\w+$", "", text).replace("d", "e"))


def element_of(text: str) -> Element | None:
    """``a(i)%b`` as names with subscripts, or ``None`` when it is not a variable."""
    try:
        node = parse_expression(text)
    except ExpressionError:
        return None
    return _element(node, text) if node.kind == "reference" else None


def _element(node: Node, text: str) -> Element:
    return tuple((name.lower(), None if subs is None else tuple(squeeze(text[item.start:item.end]) for item in subs))
                 for name, subs in node.parts)


@dataclass(frozen=True)
class Read:
    """A variable read by a statement, or the result of a function it calls."""

    element: Element
    procedure: str
    line: int
    #: Set when this is a function's result: the function called there.
    function: str | None = None
    #: Which of several references to that function in the statement.
    number: int = 0
    #: What an operator hands its function, as written; ``None`` for a function called by name.
    operands: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Part:
    """One term of a sum. ``factors`` are given when it is a product."""

    text: str
    sign: str = "+"
    reads: tuple[Read, ...] = ()
    #: ``(operator, text)`` of each factor, the first with ``*``.
    factors: tuple[tuple[str, str], ...] = ()
    #: The value when the term is one number.
    constant: float | None = None
    problem: str | None = None
    #: The operator functions the field went through.
    via: tuple[tuple[tuple[str, str], ...], ...] = ()

    @property
    def plain(self) -> bool:
        """The term is one variable and nothing else."""
        return len(self.reads) == 1 and not self.factors and not self.problem \
            and self.text == spell(self.reads[0].element)


@dataclass
class _Env:
    """The routine and line an expression belongs to, and an operator function's operands."""

    scope: Scope
    line: int
    text: str
    operands: dict[str, tuple[Node, "_Env"]] = field(default_factory=dict)
    depth: int = 0
    calls: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Computed:
    """What an assignment does: its role, its terms, and any outer max or min."""

    #: ``reset``, ``constant``, ``copy``, ``unchanged`` (its own value again), ``accumulate``, ``scale``, ``set``,
    #: ``update`` (its own value used another way) or ``unresolved``.
    role: str
    parts: tuple[Part, ...]
    #: The target's own earlier value, when it is read.
    prior: tuple[Read, ...] = ()
    bounded_by: str | None = None


class Terms:
    def __init__(self, pinned: PinnedSource):
        self.pinned, self.index = pinned, pinned.index
        self._effects: dict[str, FunctionEffects | None] = {}
        self._scalars: dict[str, frozenset[str]] = {}

    # ------------------------------------------------------------- entry

    def compute(self, scope: Scope, line: int, target: Element, expression: str, suffix: Element) -> Computed:
        """What ``target%suffix`` is computed from at one statement."""
        own = target + suffix
        try:
            node = parse_expression(expression)
        except ExpressionError as problem:
            return Computed("unresolved", (Part(expression, problem=f"the expression was not parsed: {problem}"),))
        env = _Env(scope, line, expression)
        while node.kind == "group":
            node = node.children[0]
        if not suffix and node.kind == "reference" and len(node.parts) == 1 and node.parts[0][1] \
                and _EXTREMUM.match(node.parts[0][0]) and self._intrinsic(scope, node.parts[0][0]):
            for argument in node.parts[0][1]:
                found = _role(tuple(self.parts(argument, env, ())), own)
                if found.role == "accumulate":
                    return replace(found, bounded_by=expression)
            env.calls.clear()
        return _role(tuple(self.parts(node, env, suffix)), own)

    def expression(self, scope: Scope, line: int, text: str, suffix: Element = ()) -> tuple[Part, ...]:
        """The terms of an expression that is not assigned, such as an argument."""
        try:
            node = parse_expression(text)
        except ExpressionError as problem:
            return (Part(text, problem=f"the expression was not parsed: {problem}"),)
        return tuple(self.parts(node, _Env(scope, line, text), suffix))

    # ------------------------------------------------------------- terms

    def _intrinsic(self, scope: Scope, name: str) -> bool:
        """Whether a name followed by brackets is a function Fortran supplies.

        ``real :: exp`` only gives the intrinsic a type: a number without a
        dimension cannot take a subscript.
        """
        if self.index.procedure(name) is not None:
            return False
        kind = self.pinned.names.resolve(scope, name).kind
        if kind == LOCAL:
            routine = scope.proc.name.lower()
            if routine not in self._scalars:
                self._scalars[routine] = names_in(self.index, scope).scalars
            return name.lower() in self._scalars[routine]
        return kind == UNDECLARED

    def parts(self, node: Node, env: _Env, suffix: Element) -> list[Part]:
        text = env.text[node.start:node.end].strip()
        if node.kind == "group":
            return self.parts(node.children[0], env, suffix)
        if node.kind == "reference":
            return self._reference(node, env, suffix, text)
        if node.kind in ("binary", "unary"):
            use = self._operator(node, env)
            if use is not None:
                return self._inline(use, node, env, suffix, text)
            if suffix:
                return [Part(text, problem=f"operator ({node.value}) on a record is not in the facts here")]
            if node.value in ("+", "-"):
                left = self.parts(node.children[0], env, ()) if node.kind == "binary" else []
                right = self.parts(node.children[-1], env, ())
                return left + ([_negated(part) for part in right] if node.value == "-" else right)
            if node.kind == "binary" and node.value in ("*", "/"):
                return [self._product(node, env, text)]
            return [self._joined(text, [part for child in node.children for part in self.parts(child, env, ())])]
        if suffix:
            return [Part(text, problem=f"{text} is not a record")]
        if node.kind == "opaque":
            return [self._joined(text, [part for child in node.children for part in self.parts(child, env, ())])]
        return [Part(text, constant=number(text))]

    @staticmethod
    def _joined(text: str, inner: list[Part], factors: tuple[tuple[str, str], ...] = ()) -> Part:
        """Several terms used together in one value."""
        problems = [part.problem for part in inner if part.problem]
        return Part(text, reads=tuple(dict.fromkeys(read for part in inner for read in part.reads)), factors=factors,
                    problem="; ".join(dict.fromkeys(problems)) or None,
                    via=tuple(dict.fromkeys(step for part in inner for step in part.via)))

    def _product(self, node: Node, env: _Env, text: str) -> Part:
        """``a * b / c`` kept as its factors, so a conversion stays visible."""
        chain: list[tuple[str, Node]] = []

        def walk(item: Node, operator: str) -> None:
            if item.kind == "binary" and item.value in ("*", "/") and self._operator(item, env) is None:
                walk(item.children[0], operator)
                # Only the left side of a chain is unbracketed.
                chain.append((item.value, item.children[1]))
            else:
                chain.append((operator, item))

        walk(node, "*")
        inner = [(operator, self.parts(item, env, ()), env.text[item.start:item.end].strip()) for operator, item in chain]
        return self._multiplied([(operator, parts, found) for operator, parts, found in inner])

    def _multiplied(self, chain: list[tuple[str, list[Part], str]]) -> Part:
        factors: list[tuple[str, str]] = []
        for operator, parts, text in chain:
            one = parts[0] if len(parts) == 1 else None
            if one and one.factors and operator == "*":
                factors.extend(one.factors)
            elif one and one.sign == "+" and (one.plain or one.constant is not None):
                factors.append((operator, one.text))
            else:
                factors.append((operator, text))
        shown = factors[0][1] + "".join(f" {operator} {text}" for operator, text in factors[1:])
        return self._joined(shown, [part for _, parts, _ in chain for part in parts], tuple(factors))

    def _reference(self, node: Node, env: _Env, suffix: Element, text: str) -> list[Part]:
        element = _element(node, env.text)
        root, subscripts = element[0]
        if root in env.operands:
            actual, outer = env.operands[root]
            # Subscripts of the function's own variables mean nothing outside it.
            rest = tuple((name, None if subs is None else tuple(item if item.isdigit() else ANY for item in subs))
                         for name, subs in element[1:])
            return self.parts(actual, outer, rest + suffix)
        binding = self.pinned.names.resolve(env.scope, root)
        supplied = subscripts is not None and len(element) == 1 and self._intrinsic(env.scope, root)
        if binding.kind in VARIABLES and not supplied:
            full = element + suffix
            return [Part(spell(full), reads=(Read(full, env.scope.proc.name, env.line),))]
        proc = self.index.procedure(root)
        if binding.kind == PROCEDURE and proc is not None and proc.kind == "function":
            seen = env.calls[root] = env.calls.get(root, -1) + 1
            read = Read(element[1:] + suffix, env.scope.proc.name, env.line, proc.name, seen)
            return [Part(text, reads=(read,))]
        if supplied:
            if suffix:
                return [Part(text, problem=f"{root} is not a function in the facts")]
            arguments = node.parts[0][1] or []
            return [self._joined(text, [part for item in arguments for part in self.parts(item, env, ())])]
        return [Part(text, problem=f"what {root} is in {env.scope.proc.name} is not settled: {binding.describe()}")]

    # --------------------------------------------------- record operators

    def _operator(self, node: Node, env: _Env) -> OperatorUse | None:
        texts = [squeeze(env.text[child.start:child.end]) for child in node.children]
        for use in self.index.operators_by_site().get((env.scope.proc.name.lower(), env.line), ()):
            sides = ([squeeze(use.left)] if use.left else []) + [squeeze(use.right)]
            if use.operator == node.value and sides == texts:
                return use
        return None

    def _inline(self, use: OperatorUse, node: Node, env: _Env, suffix: Element, text: str) -> list[Part]:
        """A record operator, replaced by what its function does to one field."""
        def stop(why: str) -> list[Part]:
            return [Part(text, problem=why)]

        if not use.resolved or use.function is None:
            possible = f" (possible: {', '.join(use.candidates)})" if use.candidates else ""
            return stop(f"operator ({use.operator}) is unresolved: {use.reason}{possible}")
        if env.depth >= MAX_INLINE:
            return stop(f"more than {MAX_INLINE} operator functions inside each other")
        name = use.function
        if name not in self._effects:
            self._effects[name] = function_effects(self.index, name)
        effects = self._effects[name]
        if effects is None or effects.function.unsupported or not effects.function.result:
            return stop(f"what {name} does was not read")
        if not suffix:
            return stop(f"{name} returns a whole value, and no single field was asked for")
        function, result = effects.function, effects.function.result.lower()
        effect = next((item for item in effects.fields if item.name.lower() == suffix[0][0]), None)
        if effect is None:
            return stop(f"{name} returns a record without {suffix[0][0]}")
        if effects.notes:
            return self._entered(use, node, env, suffix, text, " ".join(effects.notes))
        if effect.status == "missing":
            left = f"it keeps its declared default {effect.initial}" if effect.initial else "it is undefined"
            return stop(f"{name} ({function.file}:{function.line}) never assigns {effect.name}; {left}")
        if effect.status == "whole_record":
            rows = [(line, statement) for line, statement in function.body
                    if (found := _action(statement)) and squeeze(found[0]) == result]
        else:
            rows = [(item.line, item.statement) for item in effect.assignments]
            if effect.status == "assigned" and rows and not effect.assignments[-1].branches:
                rows = rows[-1:]
        assigned = [(line, statement, found) for line, statement in rows
                    if (found := _action(statement)) is not None]
        if len(assigned) != 1 or len(rows) != 1:
            return self._entered(use, node, env, suffix, text, f"{name} assigns {effect.name} in {len(rows)} places, at "
                                 f"{function.file}:{', '.join(str(line) for line, _ in rows)}")
        line, statement, (target, _, expression) = assigned[0]
        written = element_of(target)
        names = path_of(suffix).split("%")
        if written is None or [item for item, _ in written[1:]] != names[:len(written) - 1]:
            return stop(f"{name} sets only part of {effect.name}, at {function.file}:{line}")
        try:
            inner = parse_expression(expression)
            scope = self.pinned.scope(name)
        except (ExpressionError, Unverifiable) as problem:
            return stop(f"{name}: {problem}")
        dummies = [argument.lower() for argument, _ in function.arguments]
        operands = dict(zip(dummies, ((child, env) for child in node.children)))
        body = _Env(scope, line, expression, operands, env.depth + 1)
        if any(root == result for root in _roots(inner)):
            return self._entered(use, node, env, suffix, text,
                                 f"{name} reads the result it is building, at {function.file}:{line}")
        parts = self.parts(inner, body, suffix[len(written) - 1:])
        step = (("operator", use.operator), ("function", name), ("at", f"{function.file}:{line}"),
                ("statement", statement))
        note = () if effect.status != "conditional" else ((
            "note", f"not on every path; otherwise {effect.name} keeps its declared default {effect.initial or '(none)'}"),)
        return [replace(part, via=(step + note, *part.via)) for part in parts]


    def _entered(self, use: OperatorUse, node: Node, env: _Env, suffix: Element, text: str, why: str) -> list[Part]:
        """An operator function too involved to replace by one term: its result is read like any function's."""
        if env.operands or use.function is None:
            return [Part(text, problem=why)]
        operands = tuple(env.text[child.start:child.end].strip() for child in node.children)
        read = Read(suffix, env.scope.proc.name, env.line, use.function, operands=operands)
        step = (("operator", use.operator), ("function", use.function), ("note", f"followed as a call: {why}"))
        return [Part(text, reads=(read,), via=(step,))]


def _action(statement: str) -> tuple[str, str, str] | None:
    """The assignment a statement makes, one behind a one-line ``if`` included."""
    text = _LABEL.sub("", statement)
    guard = None if _assignment(text) else _IF.match(text)
    close = _closing(text, guard.end() - 1) if guard else None
    return _assignment(text if close is None else text[close + 1:].strip())


def _roots(node: Node) -> list[str]:
    found = [node.parts[0][0]] if node.kind == "reference" else []
    for child in [*node.children, *(item for _, subs in node.parts for item in subs or ())]:
        found.extend(_roots(child))
    return found


def _negated(part: Part) -> Part:
    return replace(part, sign="-" if part.sign == "+" else "+")


def _role(parts: tuple[Part, ...], own: Element) -> Computed:
    """How the target's earlier value enters, and what the rest of the sum is."""
    if any(part.problem for part in parts):
        return Computed("unresolved", parts)
    me, path = spell(own), path_of(own)

    def reads_own(part: Part) -> bool:
        return any(read.function is None and path_of(read.element) == path for read in part.reads)

    mine = [part for part in parts if part.plain and part.sign == "+" and part.text == me]
    rest = tuple(part for part in parts if part not in mine)
    if len(mine) == 1 and rest and not any(reads_own(part) for part in rest):
        return Computed("accumulate", rest, mine[0].reads)
    if len(parts) == 1:
        one = parts[0]
        if one.constant is not None:
            return Computed("reset" if one.constant == 0 else "constant", parts)
        if mine:
            return Computed("unchanged", parts, one.reads)
        if one.factors and one.sign == "+" and one.factors[0][1] == me and \
                sum(path_of(read.element) == path for read in one.reads) == 1:
            own_read = tuple(read for read in one.reads if path_of(read.element) == path)
            return Computed("scale", parts, own_read)
        if one.plain and one.sign == "+" and not reads_own(one):
            return Computed("copy", parts)
    if any(path_of(element) == path[:len(path_of(element))] for part in parts for read in part.reads
           for text in read.operands or () if (element := element_of(text))):
        # The earlier value goes in as an operand, and is met again inside the function.
        return Computed("update", parts)
    prior = tuple(read for part in parts for read in part.reads if read.function is None and path_of(read.element) == path)
    return Computed("update" if prior else "set", parts, prior)
