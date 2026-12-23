"""What a name stands for in one routine, read from pinned source.

``call pay(x)`` calls whatever ``pay`` is *there*: after ``use second, only:
pay => pay_more`` it is another routine, and after ``use tables, only: rate``
``rate(2)`` is an array element. The facts keep neither import renames nor a
module's own ``use`` and ``private`` statements, so matching on spelling alone
reports calls and shared variables that do not exist.

:class:`Names` follows Fortran's order: the routine's own declarations, then its
imports, then its host's names, then external routines. Each answer is a
:class:`Binding`. Whatever the source does not settle is ``unresolved`` with a
message, never a guess: a generic name, a module that is not in the source, two
imports of one name, a name given a meaning by ``associate`` or ``block``.

Variables and their types come from the facts. Only the statements that decide
visibility are read from the text; expressions are not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Iterable

from tamandua.index.operators import (
    _ACCESS, _ATTRIBUTE_ACCESS, _BLOCK, _DERIVED, _END_INTERFACE, _END_TYPE, _MODULE, _REBIND, _TYPE_OPEN,
)
from tamandua.index.operators import _INTERFACE as _INTERFACE_NAME
from tamandua.index.reads import _LABEL, LogicalStatement, split_top_level

if TYPE_CHECKING:
    from tamandua.index.pinned import PinnedSource, Scope

PROCEDURE, MODULE_VARIABLE, LOCAL, ARGUMENT = "procedure", "module_variable", "local", "argument"
TYPE, UNDECLARED, UNRESOLVED = "type", "undeclared", "unresolved"

_DEFINITION = re.compile(
    r"^(?:(?:pure|impure|elemental|recursive|non_recursive|module|integer|real|logical|complex|character"
    r"|double\s*precision|type|class)(?:\s*\*\s*\d+)?(?:\s*\([^()]*\))?\s*)*"
    r"\b(subroutine|function|program)\s+([a-z_]\w*)", re.IGNORECASE)
_INTERFACE = re.compile(r"^(?:abstract\s+)?interface\b(?!\s*[=%(])", re.IGNORECASE)
_SUBMODULE = re.compile(r"^submodule\s*\([^)]*\)\s*([a-z_]\w*)$", re.IGNORECASE)
_SEPARATE = re.compile(r"^module\s+procedure\s+([a-z_]\w*)$", re.IGNORECASE)
_END_UNIT = re.compile(r"^end\s*(?:(?:subroutine|function|program|module|submodule|procedure)\b.*)?$", re.IGNORECASE)
_USE = re.compile(r"^use\b\s*(?:,\s*(?:non_)?intrinsic\s*)?(?:::)?\s*([a-z_]\w*)\s*(?:,\s*(only\s*:)?(.*))?$",
                  re.IGNORECASE)
_EXTERNAL = re.compile(r"^external\b\s*(?:::)?\s*([a-z_].*)$", re.IGNORECASE)
_PROCEDURE = re.compile(r"^procedure\s*\([^()]*\)([^:]*)::\s*(.*)$", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"^(?:dimension|allocatable|pointer|target|common)\b(?!\s*[=%(])(.*)$", re.IGNORECASE)
_BRACKETED = re.compile(r"\b([a-z_]\w*)\s*\(", re.IGNORECASE)
_INCLUDE = re.compile(r"^#?\s*include\b\s*['\"<]", re.IGNORECASE)
_ASSIGNED = re.compile(r"^([a-z_]\w*)\s*\([^()]*\)\s*=(?![=>])", re.IGNORECASE)
_SPECIFICATION = re.compile(r"::|^(?:integer|real|double\s*precision|complex|logical|character|type|class|external"
                            r"|dimension|procedure)\b", re.IGNORECASE)
_LEADING = re.compile(r"\s*([a-z_]\w*)", re.IGNORECASE)


def _names(text: str) -> set[str]:
    """The leading name of each entity in a list."""
    return {match.group(1).lower() for part in split_top_level(text) if (match := _LEADING.match(part))}


@dataclass(frozen=True)
class Binding:
    """What a name turned out to be, and the statements that decided it."""

    kind: str
    name: str
    #: The module or host it is declared in; ``None`` for an external routine.
    owner: str | None = None
    at: str | None = None
    message: str = ""
    via: tuple[tuple[str, str], ...] = field(default=(), compare=False)
    vartype: str | None = field(default=None, compare=False)

    @property
    def key(self) -> tuple:
        return self.kind, self.name, self.owner, self.at

    def json(self) -> dict[str, Any]:
        return {"kind": self.kind, "name": self.name, "declared_in": self.owner, "at": self.at,
                "through": [{"at": at, "statement": text} for at, text in self.via]}

    def describe(self) -> str:
        if self.message:
            return self.message
        what = {MODULE_VARIABLE: "a variable", LOCAL: "a local name", ARGUMENT: "an argument",
                TYPE: "a derived type", PROCEDURE: "a procedure"}.get(self.kind)
        if what is None:
            return f"nothing visible here declares {self.name}"
        return f"it is {what}, {self.name}{f' of {self.owner}' if self.owner else ''} ({self.at})"


@dataclass(eq=False)
class Unit:
    """A module or a routine: one place where names are declared."""

    kind: str
    name: str
    file: str
    start: int
    end: int
    parent: "Unit | None"
    children: list["Unit"] = field(default_factory=list)
    statements: list[LogicalStatement] = field(default_factory=list)

    @property
    def at(self) -> str:
        return f"{self.file}:{self.start}"


@dataclass(frozen=True)
class Import:
    module: str
    only: bool
    #: ``(local name, name in the module)``
    names: tuple[tuple[str, str], ...]
    at: str
    text: str


@dataclass
class Spec:
    """The statements of one unit that decide what its names mean."""

    imports: list[Import] = field(default_factory=list)
    external: dict[str, LogicalStatement] = field(default_factory=dict)
    generics: dict[str, LogicalStatement] = field(default_factory=dict)
    pointers: dict[str, LogicalStatement] = field(default_factory=dict)
    #: Names an ``associate``, ``select type`` or ``block`` gives a meaning.
    constructs: dict[str, LogicalStatement] = field(default_factory=dict)
    types: dict[str, LogicalStatement] = field(default_factory=dict)
    arrays: set[str] = field(default_factory=set)
    #: ``name(...) = ...``: an array, a substring or a statement function, never a call.
    assigned: set[str] = field(default_factory=set)
    private: set[str] = field(default_factory=set)
    public: set[str] = field(default_factory=set)
    private_default: bool = False
    #: A statement that may declare anything, such as ``include``.
    opaque: LogicalStatement | None = None


def _read_spec(unit: Unit) -> Spec:
    spec = Spec()
    interface = block = 0
    abstract = in_type = False
    for item in unit.statements:
        code = _LABEL.sub("", item.text).strip()
        if interface:
            if _END_INTERFACE.match(code):
                interface -= 1
            elif not abstract and (body := _DEFINITION.match(code)):
                spec.external[body.group(2).lower()] = item
            continue
        if in_type:
            in_type = not _END_TYPE.match(code)
            continue
        if _INTERFACE.match(code):
            interface, opened = 1, _INTERFACE_NAME.match(code)
            abstract = code.lower().startswith("abstract")
            if opened and not opened.group(2) and opened.group(4).strip():
                spec.generics[opened.group(4).strip().lower()] = item
            continue
        if opened := _TYPE_OPEN.match(code):
            in_type = True
            spec.types[opened.group(1).lower()] = item
            if re.match(r"^type\s*,[^:]*\bprivate\b", code, re.IGNORECASE):
                spec.private.add(opened.group(1).lower())
            continue
        if _BLOCK.match(code):
            block += 1
            continue
        if block and re.match(r"^end\s*block\b", code, re.IGNORECASE):
            block -= 1
            continue
        use = _USE.match(code)
        if _INCLUDE.match(code) or (use and block):
            spec.opaque = spec.opaque or item
        elif use:
            renames = []
            for part in split_top_level(use.group(3) or ""):
                local, arrow, remote = (piece.strip().lower() for piece in part.partition("=>"))
                if local:
                    renames.append((local, remote if arrow else local))
            spec.imports.append(Import(use.group(1).lower(), bool(use.group(2)), tuple(renames),
                                       f"{unit.file}:{item.line}", item.text))
        elif rebind := _REBIND.match(code):
            for part in split_top_level(rebind.group(1)):
                if "=>" in part:
                    spec.constructs.update(dict.fromkeys(_names(part), item))
        elif block and _SPECIFICATION.search(code):
            spec.constructs.update({word.lower(): item for word in re.findall(r"[A-Za-z_]\w*", code)})
        elif external := _EXTERNAL.match(code):
            spec.external.update(dict.fromkeys(_names(external.group(1)), item))
        elif declared := _PROCEDURE.match(code):
            where = spec.pointers if "pointer" in declared.group(1).lower() else spec.external
            where.update(dict.fromkeys(_names(declared.group(2)), item))
        elif attribute := _ATTRIBUTE.match(code):
            spec.arrays.update(name.lower() for name in _BRACKETED.findall(attribute.group(1)))
        elif unit.kind == "module" and (access := _ACCESS.match(code)):
            if access.group(2):
                (spec.private if access.group(1).lower() == "private" else spec.public).update(_names(access.group(2)))
            elif access.group(1).lower() == "private":
                spec.private_default = True
        elif assigned := _ASSIGNED.match(code):
            spec.assigned.add(assigned.group(1).lower())
        if unit.kind == "module" and (access := _ATTRIBUTE_ACCESS.match(code)):
            (spec.private if access.group(1).lower() == "private" else spec.public).update(_names(access.group(2)))
    return spec


def _is_array(name: str, declaration: str | None) -> bool:
    attributes, separator, entity = (declaration or "").partition("::")
    if not separator:
        attributes, entity = "", attributes
    return bool(re.search(r"\bdimension\b", attributes, re.IGNORECASE)
                or re.search(rf"\b{re.escape(name)}\s*\(", entity, re.IGNORECASE))


class Names:
    """Name lookup over one :class:`PinnedSource`."""

    def __init__(self, source: "PinnedSource"):
        self.source = source
        self._units: dict[str, list[Unit]] = {}
        self._specs: dict[int, Spec] = {}
        self._modules: dict[str, list[Unit]] = {}
        self._found: dict[tuple[int, str], Binding] = {}

    # ---------------------------------------------------------- structure

    def units(self, file: str) -> list[Unit]:
        """Every module and routine in a file, each with only its own statements."""
        if file not in self._units:
            found: list[Unit] = []
            stack: list[Unit] = []
            interface = False
            for item in self.source.statements(file):
                code = _LABEL.sub("", item.text).strip()
                opened = None
                if interface:
                    interface = not _END_INTERFACE.match(code)
                elif _INTERFACE.match(code):
                    interface = True
                elif match := _DEFINITION.match(code):
                    opened = match.group(1).lower(), match.group(2)
                elif match := _MODULE.match(code):
                    opened = "module", match.group(1)
                elif match := _SUBMODULE.match(code):
                    opened = "submodule", match.group(1)
                elif match := _SEPARATE.match(code):
                    opened = "procedure", match.group(1)
                elif _END_UNIT.match(code):
                    if stack:
                        stack.pop().end = item.line
                    continue
                if opened:
                    unit = Unit(opened[0], opened[1].lower(), file, item.line, item.end_line, stack[-1] if stack else None)
                    if stack:
                        stack[-1].children.append(unit)
                    stack.append(unit)
                    found.append(unit)
                elif stack:
                    stack[-1].statements.append(item)
            self._units[file] = found
        return self._units[file]

    def unit(self, scope: "Scope") -> Unit | None:
        found = [unit for unit in self.units(scope.file)
                 if unit.start == scope.start and unit.name == scope.proc.name.lower()]
        return found[0] if len(found) == 1 else None

    def spec(self, unit: Unit) -> Spec:
        if id(unit) not in self._specs:
            self._specs[id(unit)] = _read_spec(unit)
        return self._specs[id(unit)]

    def modules(self, name: str) -> list[Unit]:
        if name not in self._modules:
            pattern = re.compile(rf"\bmodule\s+{re.escape(name)}\b")
            self._modules[name] = [unit for file, text in self.source._folded.items() if pattern.search(text)
                                   for unit in self.units(file) if unit.kind == "module" and unit.name == name]
        return self._modules[name]

    # ------------------------------------------------------------- lookup

    def module_variable(self, module: str, name: str) -> Binding:
        """Look up a declaration in its defining module, without following imports."""
        units = self.modules(module)
        if len(units) == 1:
            found = self._own(units[0], name)
            if found is not None and found.kind == MODULE_VARIABLE:
                return found
        return Binding(UNRESOLVED, name, message=f"cannot locate a unique declaration of {name} in {module}")

    def import_spellings(self, name: str) -> list[str]:
        """Candidate spellings, including chained renames. Resolve each at its use site."""
        renames: dict[str, set[str]] = {}
        for file, text in self.source.files.items():
            if "=>" not in text:
                continue
            for unit in self.units(file):
                for use in self.spec(unit).imports:
                    for local, remote in use.names:
                        if local != remote:
                            renames.setdefault(remote, set()).add(local)
        seen, pending = {name}, [name]
        while pending:
            for local in renames.get(pending.pop(), ()):
                if local not in seen:
                    pending.append(local)
                    seen.add(local)
        return sorted(seen)

    def resolve(self, scope: "Scope", name: str) -> Binding:
        """What ``name`` is in a routine."""
        unit, name = self.unit(scope), name.strip().lower()
        if unit is None:
            return Binding(UNRESOLVED, name, message=f"the limits of {scope.proc.name} could not be read")
        key = id(unit), name
        if key not in self._found:
            found = self._lookup(unit, name)
            if any(self.source.conditional(at.rpartition(":")[0], int(at.rpartition(":")[2])) for at, _ in found.via):
                found = Binding(UNRESOLVED, name, message=f"what {name} means depends on a preprocessor condition",
                                via=found.via)
            self._found[key] = found
        return self._found[key]

    def names_of(self, scope: "Scope", target: Binding) -> list[str]:
        """The names by which a routine can see ``target``, a renamed import included."""
        unit = self.unit(scope)
        if unit is None:
            return []
        names, seen, waiting = {target.name}, set(), [unit]
        while waiting:
            here = waiting.pop()
            if id(here) in seen:
                continue
            seen.add(id(here))
            if here.parent:
                waiting.append(here.parent)
            for use in self.spec(here).imports:
                names.update(local for local, remote in use.names if local != remote)
                waiting.extend(self.modules(use.module))
        return [name for name in sorted(names) if self.resolve(scope, name).key == target.key]

    def _lookup(self, unit: Unit, name: str) -> Binding:
        here: Unit | None = unit
        while here is not None:
            found = self._inside(here, name, frozenset())
            if found is not None:
                return found
            here = here.parent
        return self._external(name)

    def _external(self, name: str, via: tuple[tuple[str, str], ...] = ()) -> Binding:
        places = [unit for unit in self._defined(name) if unit.parent is None]
        if len(places) == 1:
            return Binding(PROCEDURE, name, None, places[0].at, via=via)
        if places:
            return Binding(UNRESOLVED, name, via=via, message=f"{name} is defined more than once: "
                           f"{', '.join(unit.at for unit in places)}")
        return Binding(UNDECLARED, name, via=via)

    def _defined(self, name: str) -> list[Unit]:
        return [unit for at in self.source.definitions(name) for unit in self.units(at.rpartition(":")[0])
                if unit.at == at and unit.name == name]

    def _inside(self, unit: Unit, name: str, active: frozenset) -> Binding | None:
        """The name as a unit declares or imports it; ``None`` when it does neither."""
        return self._own(unit, name) or self._imported(unit, name, active)

    def _own(self, unit: Unit, name: str) -> Binding | None:
        spec, source = self.spec(unit), self.source

        def row(item: LogicalStatement) -> tuple[tuple[str, str], ...]:
            return ((f"{unit.file}:{item.line}", item.text),)

        def open_(message: str, item: LogicalStatement | None = None) -> Binding:
            return Binding(UNRESOLVED, name, message=message, via=row(item) if item else ())

        if name in spec.constructs:
            return open_(f"an ASSOCIATE, SELECT TYPE or BLOCK in {unit.name} gives {name} its own meaning",
                         spec.constructs[name])
        if name in spec.pointers:
            return open_(f"{name} is a procedure pointer", spec.pointers[name])
        if unit.kind == "module":
            variable, argument = source.index.module_variables.get((unit.name, name)), None
        else:
            proc = source.index.procedure(unit.name)
            if proc is None or source.file(proc.path) != unit.file or len(source.definitions(unit.name)) > 1:
                return open_(f"the facts do not describe the {unit.name} at {unit.at}")
            argument = next((item for item in proc.arguments if item.name.lower() == name), None)
            variable = argument or next((item for item in proc.locals if item.name.lower() == name), None)
        if variable is not None:
            place = f"{unit.file}:{variable.line}"
            via = ((place, variable.declaration or variable.name),)
            kind = MODULE_VARIABLE if unit.kind == "module" else ARGUMENT if argument else LOCAL
            found = Binding(kind, name, unit.name, place, via=via, vartype=variable.vartype)
            if argument or _is_array(name, variable.declaration) or name in spec.arrays or name in spec.assigned:
                return found
            attributes = (variable.declaration or "").partition("::")[0]
            external = name in spec.external or re.search(r"\bexternal\b", attributes, re.IGNORECASE)
            if external:
                return self._external(name, via)
            # `real :: chg_par` types the result of an external function.
            if kind == LOCAL and name != unit.name and any(
                    item.parent is None and item.kind == "function" for item in self._defined(name)):
                if re.match(r"\s*character\b", variable.vartype or variable.declaration or "", re.IGNORECASE):
                    return open_(f"{name} may be a substring or a function: it is declared only as a character")
                return self._external(name, via)
            return found
        if name in spec.generics:
            return open_(f"{name} is a generic name; which procedure it calls depends on the arguments",
                         spec.generics[name])
        inner = [child for child in unit.children if child.name == name]
        if len(inner) == 1 and inner[0].kind in ("subroutine", "function"):
            return Binding(PROCEDURE, name, unit.name, inner[0].at)
        if inner:
            return open_(f"{name} is defined more than once in {unit.name}")
        if name in spec.external:
            return self._external(name, row(spec.external[name]))
        if name in spec.types:
            return Binding(TYPE, name, unit.name, f"{unit.file}:{spec.types[name].line}", via=row(spec.types[name]))
        if name in spec.arrays:
            return Binding(LOCAL, name, unit.name, unit.at)
        if name == unit.name and unit.kind == "function":
            return open_(f"inside {name} its own name may be its result or a call to itself")
        if spec.opaque or unit.kind in ("submodule", "procedure"):
            return open_(f"{unit.name} takes names from elsewhere, which are not read", spec.opaque)
        return None

    def _imported(self, unit: Unit, name: str, active: frozenset) -> Binding | None:
        """The name as ``use`` statements bring it in. All those of one module count together."""
        by_module: dict[str, list[Import]] = {}
        for use in self.spec(unit).imports:
            by_module.setdefault(use.module, []).append(use)
        found: dict[tuple, Binding] = {}
        doubts: list[Binding] = []
        for module, uses in by_module.items():
            wanted = [(remote, use, True) for use in uses for local, remote in use.names if local == name]
            renamed = {remote for use in uses for local, remote in use.names if local != remote}
            whole = next((use for use in uses if not use.only), None)
            if whole and not wanted and name not in renamed:
                wanted = [(name, whole, False)]
            for remote, use, named in wanted:
                via, places = ((use.at, use.text),), self.modules(module)
                if len(places) != 1:
                    doubts.append(Binding(UNRESOLVED, name, via=via, message=f"{name} may come from {module}, which is "
                                          f"{'defined more than once' if places else 'not in the source'}"))
                    continue
                got = self._exported(places[0], remote, active)
                if got is None and named:
                    got = Binding(UNRESOLVED, name, message=f"{module} does not offer {remote}")
                if got is None:
                    continue
                got = replace(got, via=(*via, *got.via))
                if got.kind == UNRESOLVED:
                    doubts.append(got)
                else:
                    found.setdefault(got.key, got)
        named_doubt = next((item for item in doubts if "may come from" not in item.message), None)
        if len(found) > 1:
            return Binding(UNRESOLVED, name, via=tuple(row for item in found.values() for row in item.via),
                           message=f"{name} is imported from more than one place")
        if named_doubt or (doubts and not found):
            return named_doubt or doubts[0]
        return next(iter(found.values()), None)

    def _exported(self, module: Unit, name: str, active: frozenset) -> Binding | None:
        spec = self.spec(module)
        if (module.name, name) in active or name in spec.private or (spec.private_default and name not in spec.public):
            return None
        return self._inside(module, name, active | {(module.name, name)})

    # --------------------------------------------------------- components

    def component(self, binding: Binding, parts: Iterable[str]) -> tuple[str, str]:
        """Whether a path of components exists: ``known``, ``missing`` or ``unknown``, and why."""
        vartype, module = binding.vartype, binding.owner if binding.kind == MODULE_VARIABLE else None
        index = self.source.index
        twice = index.output.duplicate_types if index.output else {}
        for part in parts:
            record = _DERIVED.match(vartype or "")
            if record is None:
                return ("missing", f"{vartype} has no components") if vartype else ("unknown", "the type is not known")
            name = record.group(2).lower()
            derived = index.derived_type(name)
            # Of two types with one name, a module means its own.
            if derived is None or (name in twice and (derived.module or "").lower() != module):
                return "unknown", f"type {name} is {'declared more than once' if derived else 'not in the facts'}"
            found = next((item for item in derived.fields if item.name.lower() == part), None)
            if found is None:
                file, _, line = derived.location.partition(":")
                line, file = re.match(r"\d*", line).group(), self.source.file(file)
                text = " ".join(self.source.lines(file, int(line), int(line))) if file and line else "extends"
                if "extends" in text.lower() or record.group(1).lower() == "class":
                    return "unknown", f"type {name} may inherit {part}"
                return "missing", f"type {name} ({derived.location}) has no component {part}"
            vartype, module = found.vartype, (derived.module or "").lower() or None
        return "known", ""
