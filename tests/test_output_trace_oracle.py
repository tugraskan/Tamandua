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
        real :: x = 0.
        real :: u
        real :: z
        integer :: i = 1
        integer :: k
        integer :: m
        real, dimension(3) :: v = 0.
"""
POOL = """\
      module pool
        real :: g = 0.
        real, dimension(3) :: w = 0.
        integer, dimension(9) :: c = 0
      end module pool
"""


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
        subscripts = ["1", "2", "i", *loops]
        return self.rng.choice([*names, *(f"{array}({self.rng.choice(subscripts)})" for array in "vvw")])

    def block(self, depth: int, loops: list[str]) -> list:
        return [self.one(depth, loops) for _ in range(self.rng.randint(2, 6 if depth else 9))]

    def one(self, depth: int, loops: list[str]):
        pick = self.rng.random()
        if pick < 0.30:
            place = self.place(loops)
            return "set", self.add(depth, f"{place} = {self.rng.randint(1, 9)}."), place
        if pick < 0.58:
            place = self.place(loops)
            return "read", self.add(depth, f"z = {place}"), place
        if pick < 0.64:
            place = self.place(loops)
            return "guarded", self.add(depth, f"if (c({self.rng.randint(1, 9)}) == 1) {place} = 5."), place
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
        value = int(sub) if sub.isdigit() else self.saved[name]["i"] if sub == "i" else local[sub]
        return holder, (root, value)

    def call(self, name: str) -> None:
        local: dict = {}
        try:
            self.run(name, self.routines[name].body, local)
        except Leave as leave:
            assert leave.args[0] == "return"

    def run(self, name: str, body: list, local: dict) -> None:
        for kind, line, what in body:
            if kind in ("set", "guarded"):
                if kind == "set" or self.rng.random() < 0.5:
                    holder, key = self.cell(name, local, what)
                    holder[key] = (name, line)
            elif kind == "read":
                holder, key = self.cell(name, local, what)
                # `u` has no value on entry; the others start from their declaration.
                self.seen[name, line, what].add(holder.get(key, "undefined" if key == "u" else "declared"))
            elif kind == "index":
                self.saved[name]["i"] = what
            elif kind == "call":
                self.call(what)
            elif kind in ("return", "exit", "cycle"):
                if self.rng.random() < 0.3:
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
        value = flow.value(Spot(element_of(place), name, line))
        assert not value.problem and not [gap for gap in value.gaps if gap["gap"] != "no_definition"], value.gaps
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
