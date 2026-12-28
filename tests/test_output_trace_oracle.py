"""The reaching definitions, checked against programs that are actually executed.

Random routines are written twice: as Fortran, for the index, and as a tree a
few lines of Python can run. The run records which assignment really supplied
every value read. The trace must list that assignment, and where it says
``proven`` it must be the only one that ever did.
"""

from __future__ import annotations

import os
import random
from collections import defaultdict
from pathlib import Path

import pytest

from tamandua.index import build_source_index
from tamandua.index.output_trace_flow import PROVEN, Flow, Spot
from tamandua.index.output_trace_terms import element_of
from tamandua.index.pinned import PinnedSource

CORPUS = os.environ.get("SWATPLUS_REFERENCE_CORPUS")
SEED = int(os.environ.get("TAMANDUA_ORACLE_SEED", "20261224"))
ROUTINES, RUNS = int(os.environ.get("TAMANDUA_ORACLE_ROUTINES", "60")), 40

HEAD = """\
      subroutine {name}
        use pool
        implicit none
        integer, target :: x = 0
        integer, target :: u
        integer :: z
        integer, pointer :: p
        integer, pointer :: q
        integer :: i = 1
        integer :: k
        integer :: m
        integer, dimension(3) :: v = 0
"""
#: Routines that set an argument, each in its own way. ``look`` and ``quit`` never do, and ``fill`` may not.
SETTERS = {
    "put": ["y = 5"],
    "tell": ["integer :: n", "read (c(1),*,iostat=y) n"],
    "fill": ["if (c(1) == 1) read (5,*) y"],
    "count": ["do y = 1, 2", "end do"],
    "list": ["write (*,*) (c(y), y = 1, 2)"],
    "aim": ["integer, pointer :: r", "integer, pointer :: s", "if (c(1) >= 0) r => y", "s => r", "s = 4"],
    "hand": ["call tell (y)"],
}
KEEPERS = {"look": ["c(9) = y"], "quit": ["return", "y = 9"]}
POOL = """\
      module pool
        integer, target :: g = 0
        integer, dimension(3) :: w = 0
        integer, dimension(9) :: c = 0
      end module pool
"""


#: Stands for the line of a value left when a routine ends, by RETURN or at its last line.
AT_END = 0


class Leave(Exception):
    pass


class Writer:
    """One random routine, as Fortran lines and as a tree of statements."""

    def __init__(self, rng: random.Random, name: str, callees: list[str]):
        self.rng, self.name, self.callees = rng, name, callees
        self.lines = HEAD.format(name=name).splitlines()
        self.body = self.block(0, [])
        self.lines.append(f"      end subroutine {name}")

    def add(self, depth: int, text: str) -> int:
        self.lines.append(" " * (8 + 2 * depth) + text)
        return len(self.lines)

    def place(self, loops: list[str]) -> str:
        names = ["x", "u", "g", "x", "g"]
        # `max(i,1)` is always `i`, and the brackets inside the subscript must not hide the assignment.
        subscripts = ["1", "2", "i", "max(i,1)", *loops]
        return self.rng.choice([*names, *(f"{array}({self.rng.choice(subscripts)})" for array in "vvw")])

    def block(self, depth: int, loops: list[str]) -> list:
        return [self.one(depth, loops) for _ in range(self.rng.randint(2, 6 if depth else 9))]

    def one(self, depth: int, loops: list[str]):
        pick = self.rng.random()
        if pick < 0.30:
            place = self.place(loops)
            return "set", self.add(depth, f"{place} = {self.rng.randint(1, 9)}"), place
        if pick < 0.36:
            routine = self.rng.choice([*SETTERS, *KEEPERS])
            place = self.rng.choice([self.place(loops), "i"])
            return "pass", self.add(depth, f"call {routine} ({place})"), (routine, place)
        if pick < 0.40:
            name, target = self.rng.choice("pq"), self.rng.choice("xugpq")
            guard = self.rng.random() < 0.5
            text = f"{name} => {target}"
            return "aim", self.add(depth, f"if (c(3) == 1) {text}" if guard else text), (name, target, guard)
        if pick < 0.43:
            name = self.rng.choice("pq")
            return "through", self.add(depth, f"{name} = 7"), name
        if pick < 0.44:
            word = self.rng.choice(["return", *(["exit", "cycle"] if loops else [])])
            return word, self.add(depth, word), True
        if pick < 0.48:
            return "many", 0, self.shape(depth, loops)
        if pick < 0.58:
            place = self.place(loops)
            return "read", self.add(depth, f"z = {place}"), place
        if pick < 0.64:
            place = self.place(loops)
            return "guarded", self.add(depth, f"if (c({self.rng.randint(1, 9)}) == 1) {place} = 5"), place
        if pick < 0.69:
            value = self.rng.randint(1, 3)
            return "index", self.add(depth, f"i = {value}"), value
        if pick < 0.76 and self.callees:
            callee = self.rng.choice(self.callees)
            return "call", self.add(depth, f"call {callee}"), callee
        if pick < 0.80 and depth:
            word = self.rng.choice(["return", *(["exit", "cycle"] if loops else [])])
            return word, self.add(depth, f"if (c({self.rng.randint(1, 9)}) == 1) {word}"), None
        if depth >= 3:
            place = self.place(loops)
            return "read", self.add(depth, f"z = {place}"), place
        if pick < 0.92:
            self.add(depth, f"if (c({self.rng.randint(1, 9)}) == 1) then")
            branches = [self.block(depth + 1, loops)]
            if self.rng.random() < 0.4:
                self.add(depth, "else if (c(2) == 0) then")
                branches.append(self.block(depth + 1, loops))
            if self.rng.random() < 0.6:
                self.add(depth, "else")
                branches.append(self.block(depth + 1, loops))
            else:
                branches.append([])
            self.add(depth, "end if")
            return "if", 0, branches
        counter = "k" if "k" not in loops else "m"
        if counter in loops:
            place = self.place(loops)
            return "read", self.add(depth, f"z = {place}"), place
        self.add(depth, f"do {counter} = 1, 3")
        body = self.block(depth + 1, [*loops, counter])
        self.add(depth, "end do")
        return "do", counter, body

    def shape(self, depth: int, loops: list[str]) -> list:
        """Statements that seldom fall together by chance, where one can come between two others unseen."""
        def line(text: str, kind: str, what) -> tuple:
            return kind, self.add(depth, text), what

        pick = self.rng.choice(["carried", "returned", "pointed"])
        if pick == "returned":
            return [line("u = 3", "set", "u"), line("return", "return", True), line("u = 4", "set", "u")]
        if pick == "pointed":
            rows = [line("p => x", "aim", ("p", "x", False)), line("p = 5", "set", "x")]
            if self.rng.random() < 0.6:
                rows.append(line("x = 6", "set", "x"))
            return [*rows, line("z = p", "read", "p")]
        if "k" in loops:
            return []
        rows = [line("v(i) = 3", "set", "v(i)")]
        self.add(depth, "do k = 1, 3")
        depth += 1
        body = [line("z = v(i)", "read", "v(i)")]
        change = self.rng.choice(["i = 2", "call put (i)", "call look (i)", ""])
        if change == "i = 2":
            body.append(line(change, "index", 2))
        elif change:
            body.append(line(change, "pass", (change.split()[1], "i")))
        depth -= 1
        self.add(depth, "end do")
        return [*rows, ("do", "k", body)]


class Machine:
    def __init__(self, routines: dict[str, Writer], rng: random.Random):
        self.routines, self.rng = routines, rng
        self.shared: dict = {}
        self.saved: dict = defaultdict(lambda: {"i": 1})
        #: ``(routine, line)`` of a read -> every assignment that supplied it.
        self.seen: dict[tuple[str, int, str], set] = defaultdict(set)

    def cell(self, name: str, local: dict, place: str):
        root, _, rest = place.partition("(")
        holder = self.shared if root in "gw" else local if root == "u" else self.saved[name]
        if not rest:
            return holder, root
        sub = rest[:-1]
        value = int(sub) if sub.isdigit() else self.saved[name]["i"] if "i" in sub else local[sub]
        return holder, (root, value)

    def store(self, name: str, local: dict, place: str, line: int) -> None:
        if place == "i":
            # Which element `v(i)` is depends on it; every setter leaves another number there.
            self.saved[name]["i"] = self.rng.randint(1, 3)
        else:
            holder, key = self.cell(name, local, place)
            holder[key] = (name, line)

    def call(self, name: str) -> None:
        local: dict = {}
        try:
            self.run(name, self.routines[name].body, local)
        except Leave as leave:
            assert leave.args[0] == "return"
        for place in ("x", "g", "u", "v(2)"):
            holder, key = self.cell(name, local, place)
            self.seen[name, AT_END, place].add(holder.get(key, "undefined" if key == "u" else "declared"))

    def run(self, name: str, body: list, local: dict) -> None:
        for kind, line, what in body:
            if kind in ("set", "guarded"):
                if kind == "set" or self.rng.random() < 0.5:
                    holder, key = self.cell(name, local, what)
                    holder[key] = (name, line)
            elif kind == "many":
                self.run(name, what, local)
            elif kind == "read":
                holder, key = self.cell(name, local, local["=>", "p"] if what == "p" else what)
                # `u` has no value on entry; the others start from their declaration.
                self.seen[name, line, what].add(holder.get(key, "undefined" if key == "u" else "declared"))
            elif kind == "index":
                self.saved[name]["i"] = what
            elif kind == "call":
                self.call(what)
            elif kind == "pass":
                routine, place = what
                if routine in SETTERS and (routine != "fill" or self.rng.random() < 0.5):
                    self.store(name, local, place, line)
            elif kind == "aim":
                pointer, target, guard = what
                if not guard or self.rng.random() < 0.5:
                    local["=>", pointer] = local.get(("=>", target)) if target in "pq" else target
            elif kind == "through":
                # Nothing is set through a pointer that is not associated: that program would not be valid.
                if local.get(("=>", what)):
                    self.store(name, local, local["=>", what], line)
            elif kind in ("return", "exit", "cycle"):
                if what or self.rng.random() < 0.3:
                    raise Leave(kind)
            elif kind == "if":
                self.run(name, self.rng.choice(what), local)
            elif kind == "do":
                for value in (1, 2, 3):
                    local[line] = value
                    try:
                        self.run(name, what, local)
                    except Leave as leave:
                        if leave.args[0] == "return":
                            raise
                        if leave.args[0] == "exit":
                            break


def test_what_really_supplied_a_value_is_always_listed(tmp_path):
    pytest.importorskip("swatplus_reference") if not (CORPUS and (Path(CORPUS) / "src").is_dir()) else None
    rng = random.Random(SEED)
    routines: dict[str, Writer] = {}
    for number in range(ROUTINES):
        name = f"r{number}"
        # Only earlier routines are called, so nothing recurses.
        routines[name] = Writer(rng, name, rng.sample(list(routines), min(3, len(routines))))
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "pool.f90").write_text(POOL)
    for name, body in {**SETTERS, **KEEPERS}.items():
        own = [text for text in body if "::" in text]
        (tmp_path / "src" / f"{name}.f90").write_text("\n".join([
            f"      subroutine {name} (y)", "        use pool, only : c", "        implicit none",
            f"        integer{', target' if name == 'aim' else ''} :: y", *(f"        {text}" for text in [
                *own, *(text for text in body if text not in own)]), f"      end subroutine {name}", ""]))
    for name, routine in routines.items():
        (tmp_path / "src" / f"{name}.f90").write_text("\n".join(routine.lines) + "\n")
    machine = Machine(routines, rng)
    for _ in range(RUNS):
        for name in rng.sample(list(routines), len(routines)):
            machine.call(name)

    index = build_source_index(tmp_path, Path(CORPUS) if CORPUS else None)
    flow = Flow(PinnedSource.open(index, tmp_path))
    proven = checked = 0
    for (name, line, place), supplied in machine.seen.items():
        value = flow.value(Spot(element_of(place), name, line or len(routines[name].lines), (), line == AT_END))
        # `aim` associates a pointer with what it is given, and that is reported.
        assert not value.problem and {gap["gap"] for gap in value.gaps} <= {"no_definition", "pointer"}, value.gaps
        listed = {(row.definition.procedure, row.definition.line) for row in value.reaches}
        where = f"{name}:{line} z = {place}\n" + "\n".join(
            f"{n} {text}" for n, text in enumerate(routines[name].lines, 1))
        assert supplied - {"undefined", "declared"} <= listed, where
        checked += 1
        only = [row for row in value.reaches if row.link == PROVEN]
        if only and only[0].how != "default":
            proven += 1
            assert len(value.reaches) == 1 and supplied == listed, where
        elif only:
            assert supplied <= {"declared", "undefined"}, where
    assert checked > ROUTINES * 3 and proven > ROUTINES / 2
