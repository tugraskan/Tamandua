"""Tracing a printed column upstream: what may be claimed, and what must not.

Most tests read a small model with one output file. They need the parser. The
last group reads real SWAT+ and needs ``TAMANDUA_TRACE_SOURCE`` (a checkout) and
``TAMANDUA_TRACE_FACTS`` (the facts built from it).
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from tamandua.index import build_source_index, load_snapshot, save_rhs, save_snapshot
from tamandua.index.output_trace import SECTIONS, _is_name, main, trace_output, trace_value
from tamandua.index.output_trace_flow import Definition, Flow, Spot, _literal_conflict
from tamandua.index.output_trace_terms import element_of, number, path_of, spell
from tamandua.index.pinned import PinnedSource
from tamandua.mcp.server import load_bundled_snapshot

CORPUS = os.environ.get("SWATPLUS_REFERENCE_CORPUS")
REAL_SOURCE, REAL_FACTS = os.environ.get("TAMANDUA_TRACE_SOURCE"), os.environ.get("TAMANDUA_TRACE_FACTS")


def _corpus_available() -> bool:
    try:
        import swatplus_reference  # noqa: F401
    except ImportError:
        return bool(CORPUS and (Path(CORPUS) / "src").is_dir())
    return True


STORE = """\
      module store_module
        type time_current
          integer :: day = 0       !! current day
          integer :: end_mo = 0    !! set to 1 if end of month
          real :: days = 0.        !! days in the period
        end type time_current
        type (time_current) :: time
        type balance
          real :: loss = 0.        !kg/ha |lost from the pool
          real :: gain = 0.        !kg/ha |added to the pool
          real :: depth = 0.       !mm    |water depth
          real :: kept = 0.        !kg/ha |never summed
        end type balance
        type (balance), dimension(:), allocatable :: bal_d
        type (balance), dimension(:), allocatable :: bal_m
        type (balance) :: balz
        type header
          character(len=8) :: day = "     day"
          character(len=8) :: loss = "    loss"
          character(len=8) :: gain = "    gain"
          character(len=8) :: depth = "   depth"
          character(len=8) :: kept = "    kept"
        end type header
        type (header) :: hdr
        type soil
          real :: no3 = 0.         !kg/ha |nitrate
        end type soil
        type (soil), dimension(:,:), allocatable :: sol
        type parameters
          real :: rate = 0.        !1/day |rate constant
        end type parameters
        type (parameters) :: prm
        real, dimension(:), allocatable :: rain   !m |rain
        real :: shared = 0.
        interface operator (+)
          module procedure bal_add
        end interface
        interface operator (/)
          module procedure bal_div
        end interface
      contains
        function bal_add (one, two) result (three)
          type (balance), intent (in) :: one
          type (balance), intent (in) :: two
          type (balance) :: three
          three%loss = one%loss + two%loss
          three%gain = one%gain + two%gain
          three%depth = one%depth + two%depth
        end function bal_add
        function bal_div (one, const) result (two)
          type (balance), intent (in) :: one
          real, intent (in) :: const
          type (balance) :: two
          if (const > 0.) two%loss = one%loss / const
          two%gain = one%gain
          if (const > 1.) then
            two%depth = one%depth / const
          else
            two%depth = one%depth
          end if
          two%kept = one%kept
        end function bal_div
      end module store_module
"""
OTHER = """\
      module other_module
        real :: shared = 5.
      end module other_module
"""
SETUP = """\
      subroutine setup
        use store_module
        implicit none
        integer :: eof = 0
        character(len=80) :: titldum = ""
        open (107,file="rates.prm")
        read (107,*,iostat=eof) titldum
        read (107,*,iostat=eof) prm%rate
        close (107)
        open (7,file="bal_day.txt")
        write (7,*) hdr
        open (8,file="bal_mon.txt")
        write (8,*) hdr
      end subroutine setup
"""
REACT = """\
      subroutine react (j)
        use store_module
        implicit none
        integer, intent (in) :: j
        integer :: k = 0
        real :: wdn = 0.
        real :: xx = 0.
        real :: water = 0.
        bal_d(j)%loss = 0.
        xx = 3.
        do k = 1, 4
          xx = prm%rate * sol(j,k)%no3
          wdn = 1. - exp(-xx)
          sol(j,k)%no3 = max(1.e-6, sol(j,k)%no3 - wdn)
          bal_d(j)%loss = bal_d(j)%loss + wdn
          xx = 7.
        end do
        if (k > 9) then
          bal_d(j)%gain = 1.5
        else
          call feed (j, water)
          bal_d(j)%gain = 0.01 * water
        end if
        bal_d(j)%depth = rain(j)
      end subroutine react
"""
FEED = """\
      subroutine feed (jj, amount)
        use store_module
        implicit none
        integer, intent (in) :: jj
        real, intent (out) :: amount
        real :: wdn
        wdn = 100.
        amount = rain(jj) * wdn
      end subroutine feed
"""
START = """\
      subroutine start_day (j)
        use store_module
        implicit none
        integer, intent (in) :: j
        bal_d(j)%loss = 0.
        bal_d(j)%kept = 4.
        sol(1,2)%no3 = 6.
      end subroutine start_day
"""
REPORT = """\
      subroutine report (j)
        use store_module
        implicit none
        integer, intent (in) :: j
        bal_m(j) = bal_m(j) + bal_d(j)
        write (7,100) time%day, bal_d(j)
        if (time%end_mo == 1) then
          bal_m(j) = bal_m(j) / time%days
          write (8,100) time%day, bal_m(j)
          bal_m(j) = balz
        end if
 100    format (i8,4f8.2)
      end subroutine report
"""
DRIVE = """\
      subroutine drive
        use store_module
        implicit none
        integer :: j = 0
        real :: a = 0.
        real :: b = 0.
        call setup
        do j = 1, 3
          rain(j) = 2.
          call start_day (j)
          call react (j)
          call report (j)
        end do
        call twice (1., a)
        call twice (rain(1), b)
        shared = a + 0.
        rain(3) = b
      end subroutine drive
"""
TWICE = """\
      subroutine twice (given, made)
        implicit none
        real, intent (in) :: given
        real, intent (out) :: made
        made = 2. * given
      end subroutine twice
"""
SHADOW = """\
      subroutine shadow
        use other_module
        implicit none
        real, dimension(3) :: rain
        real :: wdn = 0.
        rain(1) = 99.
        wdn = 98.
        shared = 97.
      end subroutine shadow
"""
ODD = """\
      subroutine odd (n)
        use store_module, only : shown => shared, sol, bal_d
        implicit none
        integer, intent (in) :: n
        real :: x = 0.
        real :: y = 0.
        integer :: eof = 0
        real, dimension(3) :: v = 0.
        real, pointer :: p
        x = 1.
        if (n > 1) goto 20
        x = 2.
 20     y = x
        shown = y
      end subroutine odd
"""
EVEN = """\
      subroutine even (n)
        use store_module, only : sol
        implicit none
        integer, intent (in) :: n
        integer :: eof = 0
        integer :: was = 0
        integer :: i = 0
        real :: x = 0.
        real, dimension(3) :: v = 0.
        real :: exp
        eof = 0
        open (9,file="z.txt",iostat=eof)
        was = eof
        v(1) = 1.
        v(2) = 2.
        x = v(2)
        x = exp(-x)
        i = 1
        v(i) = 5.
        i = 2
        x = x + v(i)
        associate (z => sol(1,1)%no3)
          x = z
        end associate
      end subroutine even
"""
TREE = {"store_module": STORE, "other_module": OTHER, "setup": SETUP, "react": REACT, "feed": FEED, "start_day": START,
        "report": REPORT, "drive": DRIVE, "twice": TWICE, "shadow": SHADOW, "odd": ODD, "even": EVEN}


def build(folder: Path, **changed: str):
    (folder / "src").mkdir(parents=True)
    for name, text in {**TREE, **changed}.items():
        (folder / "src" / f"{name}.f90").write_text(text, encoding="utf-8", newline="\n")
    return build_source_index(folder, Path(CORPUS) if CORPUS else None), folder


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus (set SWATPLUS_REFERENCE_CORPUS)")
    return build(tmp_path_factory.mktemp("trace") / "swat")


def line_of(name: str, text: str, nth: int = 1) -> str:
    """``file:line`` of the nth line holding some text."""
    found = [number_ for number_, line in enumerate(TREE[name].splitlines(), 1) if text in line]
    return f"{name}.f90:{found[nth - 1]}"


class Answer:
    """An answer with its nodes and steps by id."""

    def __init__(self, answer: dict):
        self.raw = answer
        self.nodes = {row["id"]: row for row in answer["nodes"]}
        self.steps = {row["id"]: row for row in answer["steps"]}

    def first(self) -> dict:
        ident, = self.raw["roots"][0]["nodes"]
        return self.nodes[ident]

    def set_by(self, node: dict) -> dict[str, tuple[str, str, str]]:
        return {self.steps[row["step"]]["at"]: (row["role"], row["link"], row["how"]) for row in node["set_by"]}

    def step(self, at: str, **match) -> dict:
        found = [row for row in self.steps.values() if row["at"] == at and all(row[k] == v for k, v in match.items())]
        assert len(found) == 1, (at, [row["at"] for row in self.steps.values()])
        return found[0]

    def reads(self, step: dict, term: int = 0) -> list[dict]:
        return [self.nodes[ident] for ident in step["terms"][term]["reads"]]


def column(tree, file="bal_day.txt", name="loss", **more) -> Answer:
    return Answer(trace_output(*tree, file, name, limit=500, **{"depth": 12, "steps": 200, "writers": 20, **more}))


def value(tree, at, variable, **more) -> Answer:
    return Answer(trace_value(*tree, at, variable, limit=500, **{"depth": 12, "steps": 200, "writers": 20, **more}))


# ---------------------------------------------------------- without a parser

def test_elements_keep_their_subscripts():
    element = element_of("Soil1( J )%mn(k , 2)%no3")
    assert element is not None
    assert (spell(element), path_of(element)) == ("soil1(j)%mn(k,2)%no3", "soil1%mn%no3")
    assert element_of("a + b") is None and element_of("a(") is None


@pytest.mark.parametrize("one, other, conflict", [
    ("a(1)", "a(2)", True), ("a(1)", "a(1)", False), ("a(k)", "a(2)", False), ("a", "a(2)", False),
    ("a(j,1)%b", "a(i,2)%b", True), ("a(1)%b(3)", "a(1)%b(4)", True)])
def test_only_literal_subscripts_tell_elements_apart(one, other, conflict):
    assert _literal_conflict(element_of(one), element_of(other)) is conflict


def test_numbers_are_read_as_fortran_writes_them():
    assert [number(text) for text in ("0.", "-1.e-6", "2.d0", "1.5_8", "x", "")] == [0, -1e-6, 2, 1.5, None, None]


def test_without_matching_source_nothing_is_traced(tmp_path):
    index = load_bundled_snapshot()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "hru_control.f90").write_text("      subroutine hru_control\n      end subroutine\n")
    for source, reason in ((None, "source_not_supplied"), (tmp_path, "stale_facts"), (tmp_path / "no", "source_unusable")):
        found = trace_output(index, source, "hru_nb_day.txt", "denit")
        assert (found["status"], found["reason"], found["traced"]) == ("uncertain", reason, False)
        assert "steps" not in found and found["mapping"]["status"] == "resolved"
        assert trace_value(index, source, "hru_control.f90:2", "x")["reason"] == reason


def test_a_column_that_is_not_settled_is_not_traced():
    index = load_bundled_snapshot()
    several = trace_output(index, None, "basin_sd_chamorph_aa.txt", "deg_btm")
    assert several["status"] == "ambiguous" and several["traced"] is False
    assert len(several["column_answer"]["matches"]) == 2
    missing = trace_output(index, None, "hru_nb_day.txt", "nothing_here")
    assert missing["status"] == "not_found" and missing["traced"] is False


@pytest.mark.parametrize("bad", [{"depth": 0}, {"writers": 0}, {"steps": 100000}, {"limit": 0}, {"max_bytes": 10},
                                 {"section": "nope"}, {"offset": 3}, {"offset": -1, "section": "steps"}, {"depth": True}])
def test_bounds_are_checked(bad):
    with pytest.raises(ValueError):
        trace_output(load_bundled_snapshot(), None, "hru_nb_day.txt", "denit", **bad)


# ------------------------------------------------------- the chain of a column

def test_a_daily_column_is_followed_to_its_formula_and_input_file(tree):
    found = column(tree)
    assert found.raw["mapping"]["label"] == "loss"
    assert found.first()["variable"] == "bal_d(j)%loss"
    add = found.step(line_of("react", "%loss + wdn"))
    assert add["role"] == "accumulate" and [term["term"] for term in add["terms"]] == ["wdn"]
    wdn, = found.reads(add)
    assert found.set_by(wdn) == {line_of("react", "wdn = 1."): ("set", "proven", "before")}
    formula = found.step(line_of("react", "wdn = 1."))
    assert [term["sign"] for term in formula["terms"]] == ["+", "-"]
    rate, _ = found.reads(found.step(line_of("react", "xx = prm")))
    assert rate["path"] == "prm%rate" and rate["unit"] == "1/day"
    entry, = found.raw["inputs"]
    assert (entry["file"], entry["path"], entry["read_at"]) == ("rates.prm", "prm%rate", line_of("setup", "prm%rate"))
    assert entry["columns"][0]["position"] == 1
    assert found.raw["pointers"]["dataselector"]["files"] == ["rates.prm"]
    assert [_is_name(text) for text in ("rates.prm", "recall(i)%filename", "unit_107")] == [True, False, False]


def test_a_reset_is_told_from_a_contribution_and_kills_what_came_before(tree):
    found = column(tree)
    # From the report both resets and the contribution are only candidates.
    assert found.set_by(found.first()) == {
        line_of("react", "%loss = 0."): ("reset", "candidate", "other_routine"),
        line_of("react", "%loss + wdn"): ("accumulate", "candidate", "other_routine"),
        line_of("start_day", "%loss = 0."): ("reset", "candidate", "other_routine")}
    earlier = found.nodes[found.step(line_of("react", "%loss + wdn"))["earlier_value"][0]]
    # Inside the routine its own reset always runs first, so the other one cannot matter.
    assert found.set_by(earlier) == {
        line_of("react", "%loss = 0."): ("reset", "candidate", "before"),
        line_of("react", "%loss + wdn"): ("accumulate", "candidate", "loop")}
    assert earlier["dropped"] == {"overwritten": 1}
    assert {"node": earlier["id"], "why": "overwritten", "at": [line_of("start_day", "%loss = 0.")]} in found.raw["dropped"]


def test_a_variable_reused_for_other_purposes_gives_only_the_value_in_force(tree):
    found = value(tree, line_of("react", "wdn = 1."), "xx")
    assert found.set_by(found.first()) == {line_of("react", "xx = prm"): ("set", "proven", "before")}
    assert found.first()["dropped"] == {"overwritten": 2}


def test_a_month_goes_through_the_operator_functions(tree):
    found = column(tree, "bal_mon.txt")
    average = found.step(line_of("report", "/ time%days"))
    assert average["role"] == "scale" and average["terms"][0]["factors"] == ["* bal_m(j)%loss", "/ time%days"]
    assert average["terms"][0]["via"][0]["function"] == "bal_div"
    assert "not on every path" in average["terms"][0]["via"][0]["note"]
    assert average["period_tests"] == {"time%end_mo": "set to 1 if end of month"}
    assert found.set_by(found.first()) == {average["at"]: ("scale", "proven", "before")}
    total = found.step(line_of("report", "+ bal_d(j)"))
    assert total["role"] == "accumulate" and found.reads(total)[0]["variable"] == "bal_d(j)%loss"
    earlier = found.nodes[total["earlier_value"][0]]
    assert found.set_by(earlier)[line_of("report", "= balz")] == ("reset", "candidate", "earlier_call")
    assert "nothing assigns balz%loss" in found.step(line_of("report", "= balz"))["basis"]


def test_a_field_the_operator_leaves_out_or_carries_is_said_so(tree):
    lost = column(tree, "bal_mon.txt", "kept")
    assert lost.step(line_of("report", "/ time%days"))["role"] == "unchanged"
    total = lost.step(line_of("report", "+ bal_d(j)"))
    assert total["role"] == "unresolved" and "bal_add" in total["terms"][0]["problem"]
    assert "never assigns kept" in total["terms"][0]["problem"] and "declared default 0." in total["terms"][0]["problem"]
    assert not any(node["path"] == "bal_d%kept" for node in lost.nodes.values())


def test_an_operator_function_with_branches_is_entered(tree):
    found = column(tree, "bal_mon.txt", "depth")
    average = found.step(line_of("report", "/ time%days"), role="update")
    assert average["role"] == "update" and "in 2 places" in average["terms"][0]["via"][0]["note"]
    result, = found.reads(average)
    assert result["variable"] == "two%depth" and result["may_still_hold_initial"] is True
    assert found.set_by(result) == {line_of("store_module", "two%depth = one%depth / const"): ("set", "candidate", "before"),
                                    line_of("store_module", "two%depth = one%depth", 2): ("copy", "candidate", "before")}
    one = next(node for node in found.nodes.values() if node["path"] == "one%depth")
    assert found.set_by(one) == {average["at"]: ("argument", "proven", "argument")}
    # The operand is the running total, and it leads on to the day.
    assert any(node["variable"] == "bal_d(j)%depth" for node in found.nodes.values())


def test_units_that_differ_are_reported_and_a_factor_is_kept(tree):
    depth = column(tree, name="depth").step(line_of("react", "= rain(j)"))
    assert depth["role"] == "copy"
    assert depth["units_differ"]["target_unit"] == "mm" and depth["units_differ"]["terms"] == [{"term": "rain(j)", "unit": "m"}]
    gain = column(tree, name="gain").step(line_of("react", "0.01 * water"))
    assert gain["terms"][0]["factors"] == ["* 0.01", "* water"] and "units_differ" not in gain


def test_separate_branches_stay_separate(tree):
    found = column(tree, name="gain")
    assert found.set_by(found.first()) == {
        line_of("react", "%gain = 1.5"): ("constant", "candidate", "other_routine"),
        line_of("react", "0.01 * water"): ("set", "candidate", "other_routine")}
    other = found.step(line_of("react", "0.01 * water"))
    assert other["guards"][0].endswith(f"[not: {line_of('react', 'if (k > 9)').split(':')[1]}: if (k > 9) then]")


# --------------------------------------------------------- names and arguments

def test_an_argument_leads_into_the_routine_that_sets_it(tree):
    found = column(tree, name="gain")
    water, = found.reads(found.step(line_of("react", "0.01 * water")))
    # Whether `feed` always sets it is a matter of what `feed` does, one step on.
    assert found.set_by(water) == {line_of("react", "call feed"): ("call", "candidate", "call")}
    assert "the called routine may leave it as it was" in water["set_by"][0]["doubts"]
    left = found.nodes[found.step(line_of("react", "call feed"))["leaves"]]
    assert left["variable"] == "amount" and left["through"] == [f"{line_of('react', 'call feed')} calls feed"]
    assert found.set_by(left) == {line_of("feed", "amount = rain"): ("set", "proven", "before")}
    # `feed` has its own `wdn`. The one in `react` is another variable.
    wdn = next(node for node in found.nodes.values() if node["path"] == "wdn")
    assert found.set_by(wdn) == {line_of("feed", "wdn = 100."): ("constant", "proven", "before")}


def test_an_argument_goes_back_to_the_call_the_trace_came_through(tree):
    found = value(tree, line_of("drive", "shared = a"), "a")
    given = next(node for node in found.nodes.values() if node["path"] == "given")
    assert found.set_by(given) == {line_of("drive", "twice (1."): ("argument", "proven", "argument")}
    both = value(tree, line_of("twice", "made = 2."), "given")
    assert {row[1] for row in both.set_by(both.first()).values()} == {"candidate"}
    assert len(both.first()["set_by"]) == 2


def test_the_same_spelling_elsewhere_is_another_variable(tree):
    found = column(tree, name="depth")
    rain = next(node for node in found.nodes.values() if node["path"] == "rain")
    assert rain["declared_in"] == "store_module"
    assert not any(at.startswith("shadow.f90") for at in found.set_by(rain))
    assert rain["dropped"]["other_variable"] == 1
    shared = value(tree, line_of("shadow", "shared = 97."), "shared")
    assert shared.first()["declared_in"] == "other_module" and shared.first()["initial"] == "5."


def test_a_renamed_import_is_the_same_variable(tree):
    found = value(tree, line_of("drive", "rain(3) = b"), "shared")
    # `odd` sets it as `shown`; the assignment just above it here always comes later.
    assert found.set_by(found.first()) == {line_of("drive", "shared = a"): ("set", "proven", "before")}
    before = value(tree, line_of("drive", "shared = a"), "shared")
    assert before.set_by(before.first())[line_of("odd", "shown = y")][2] == "other_routine"


def test_literal_elements_are_kept_apart(tree):
    second = value(tree, line_of("even", "x = v(2)"), "v(2)")
    assert second.set_by(second.first())[line_of("even", "v(2) = 2.")][0] == "constant"
    assert line_of("even", "v(1) = 1.") not in second.set_by(second.first())
    # `v(i)` was set for another value of `i`, so it is no proof.
    moved = value(tree, line_of("even", "x = x + v(i)"), "v(i)")
    assert all(row[1] == "candidate" for row in moved.set_by(moved.first()).values())
    assert len(moved.first()["set_by"]) == 3


# ------------------------------------------------------------ what stops it

def test_an_intrinsic_that_is_declared_is_not_an_array(tree):
    found = value(tree, line_of("even", "x = x + v(i)"), "x")
    step = found.step(line_of("even", "exp(-x)"))
    assert found.reads(step)[0]["variable"] == "x" and not found.raw["gaps"]


def test_a_jump_means_nothing_is_proven(tree):
    found = value(tree, line_of("odd", "y = x"), "x")
    assert {link for _, link, _ in found.set_by(found.first()).values()} == {"candidate"}
    assert len(found.first()["set_by"]) == 2


def test_a_variable_set_by_iostat_is_not_missed(tree):
    found = value(tree, line_of("even", "was = eof"), "eof")
    assert found.set_by(found.first()) == {
        line_of("even", "eof = 0", 2): ("reset", "candidate", "before"),
        line_of("even", "iostat=eof"): ("io_answer", "candidate", "before")}


def test_a_name_given_by_associate_is_not_guessed(tree):
    raw = trace_value(*tree, line_of("even", "x = z"), "z")
    assert (raw["status"], raw["reason"]) == ("uncertain", "unsettled_name") and "ASSOCIATE" in raw["message"]


def test_a_write_through_a_pointer_is_only_a_candidate(tmp_path):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus")
    pointed = """\
      subroutine shadow
        use store_module
        implicit none
        real, dimension(:), pointer :: p
        p => rain
        p(1) = 44.
      end subroutine shadow
"""
    drive = DRIVE.replace("rain(j) = 2.", "continue")
    found = column(build(tmp_path / "swat", shadow=pointed, drive=drive), name="depth")
    rain = next(node for node in found.nodes.values() if node["path"] == "rain")
    through = next(row for row in rain["set_by"] if found.steps[row["step"]]["at"] == "shadow.f90:6")
    assert through["link"] == "candidate" and "through pointer p" in " ".join(through["doubts"])


def test_a_loop_of_values_ends_and_is_bounded(tree):
    found = value(tree, line_of("react", "xx = prm"), "sol(j,k)%no3")
    own = found.step(line_of("react", "max(1.e-6"))
    assert own["role"] == "accumulate" and own["bounded_by"].startswith("max(")
    assert found.raw["status"] == "traced" and not found.raw["frontier"]
    looped = next(row for row in found.first()["set_by"] if row["step"] == own["id"])
    assert any("k differs between passes" in doubt for doubt in looped["doubts"])


def test_every_bound_leaves_a_way_on(tree):
    for bound, why in (({"depth": 1}, "depth"), ({"steps": 2}, "steps"), ({"writers": 1}, "writers")):
        found = column(tree, **bound)
        assert found.raw["status"] == "bounded" and why in found.raw["summary"]["stopped_by"]
        row = next(row for row in found.raw["frontier"] if row["reason"] == why)
        on = row["continue"]
        more = value(tree, on["at"], on["variable"], skip_writers=on["skip_writers"])
        assert len(more.first()["set_by"]) == row["not_followed"]
        assert {step["at"] for step in more.steps.values()} >= set(row["set_at"]) - {"declaration"}


def test_the_answer_is_cut_to_size_and_paged(tree):
    whole = column(tree).raw
    small = trace_output(*tree, "bal_day.txt", "loss", depth=12, max_bytes=9000)
    assert len(json.dumps(small, indent=1)) <= 9000 and small["size"]["rows_per_section"] < 20
    assert small["counts"]["steps"]["total"] == whole["counts"]["steps"]["total"]
    rows, offset = [], 0
    while offset is not None:
        page = trace_output(*tree, "bal_day.txt", "loss", depth=12, section="steps", offset=offset, limit=3)
        assert "nodes" not in page
        rows += page["steps"]
        offset = page["counts"]["steps"].get("next_offset")
    assert rows == whole["steps"]


def test_every_row_can_be_found_in_the_source(tree):
    found, folder = column(tree, "bal_mon.txt"), tree[1]
    for step in found.steps.values():
        if step["at"] == "declaration":
            continue
        file, _, line = step["at"].partition(":")
        text = (folder / "src" / file).read_text().splitlines()[int(line) - 1]
        assert text.strip() in step["statement"]
    assert set(found.raw["counts"]) == set(SECTIONS)


# ------------------------------------------------------------- command line

def test_the_command_answers_and_refuses(tree, tmp_path, capsys):
    index, folder = tree
    facts = save_snapshot(index, tmp_path / "swatplus-facts.json")
    save_rhs(index, tmp_path / "swatplus-rhs.json")
    where = ["--facts", str(facts), "--source", str(folder)]
    assert main(["bal_day.txt", "--column", "loss", *where]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "traced"
    assert main(["bal_day.txt", "--column", "none", *where]) == 1
    capsys.readouterr()
    assert main(["--at", line_of("react", "wdn = 1."), "--variable", "xx", *where, "--out", str(tmp_path / "a.json")]) == 0
    assert json.loads((tmp_path / "a.json").read_text())["variable"] == "xx"
    for wrong in ([], ["bal_day.txt", "--at", "a.f90:1"], ["--at", "a.f90", "--variable", "x"],
                  ["bal_day.txt", "--variable", "x"], ["--at", "a.f90:1", "--variable", "x + y"]):
        with pytest.raises(SystemExit) as stop:
            main([*wrong, *where])
        assert stop.value.code == 2
    (tmp_path / "swatplus-rhs.json").unlink()
    bare = trace_output(load_snapshot(facts), folder, "bal_day.txt", "loss")
    assert (bare["status"], bare["reason"]) == ("uncertain", "facts_without_reads")


def test_an_edit_after_the_facts_were_built_is_refused(tmp_path):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus")
    index, folder = build(tmp_path / "swat")
    with (folder / "src" / "feed.f90").open("a") as handle:
        handle.write("! edited\n")
    assert trace_output(index, folder, "bal_day.txt", "loss")["reason"] == "stale_facts"


# ------------------------------------------- what can come between, and must not be missed
#
# Each routine leaves in `z` the value of the variable read on its `z =` line. The first group are the programs of the
# review of 2026-12-28, where a compiled run gave another value than the assignment then called proven.

def _routine(name: str, body: str, declared: str = "") -> str:
    return f"""\
subroutine {name}(z)
implicit none
integer, intent(out) :: z
integer, target :: x, n
integer :: i, k, a(3), b(3)
integer, pointer :: p, q
character(len=2) :: txt = '19'
{declared}
{body}
end subroutine {name}
"""


def _called(name: str, body: str, dummy: str = "integer, intent(out) :: v") -> str:
    return f"subroutine {name}(v)\nimplicit none\n{dummy}\n{body}\nend subroutine {name}\n"


SPOTS = {
    # name: (body, variable read, the lines listed for it by their text, whether the first is proven)
    "steady": ("x = 11\nz = x", "x", ["x = 11"], True),
    "loopcarry": ("a(2) = 22\ni = 1\na(i) = 11\ndo k=1,2\n  z = a(i)\n  i = 2\nend do", "a(i)",
                  ["a(i) = 11", "a(2) = 22"], False),
    "loopcall": ("a(2) = 22\ni = 1\na(i) = 11\ndo k=1,2\n  z = a(i)\n  call advance(i)\nend do", "a(i)",
                 ["a(i) = 11", "a(2) = 22"], False),
    "directshift": ("a(2) = 22\ni = 1\na(i) = 11\ni = 2\nz = a(i)", "a(i)", ["a(i) = 11", "a(2) = 22"], False),
    "ioanswer": ("x = 11\ncall tell(x)\nz = x", "x", ["x = 11", "call tell(x)"], False),
    "fill": ("x = 11\ncall take(x)\nz = x", "x", ["x = 11", "call take(x)"], False),
    "countout": ("x = 11\ncall count(x)\nz = x", "x", ["x = 11", "call count(x)"], False),
    "argreply": ("x = 11\ncall reply(x)\nz = x", "x", ["x = 11", "call reply(x)"], False),
    "localio": ("x = 11\nread(txt,*,iostat=x) i\nz = x", "x", ["x = 11", "read(txt,*,iostat=x) i"], False),
    "ptrcond": ("i = 1\nx = 11\nif (i==1) p => x\np = 22\nz = x", "x", ["x = 11", "p = 22"], False),
    "ptrchain": ("x = 11\np => x\nq => p\nq = 22\nz = x", "x", ["x = 11", "q = 22"], False),
    "ptrplain": ("x = 11\np => x\np = 22\nz = x", "x", ["x = 11", "p = 22"], False),
    # A compiled run gave 7: the last assignment names the element another way.
    "nested": ("i = 2\na(2) = 42\na(max(i,1)) = 7\nz = a(2)", "a(2)", ["a(2) = 42", "a(max(i,1)) = 7"], False),
    "nestedif": ("i = 2\na(2) = 42\nif (i==2) a(max(i,1)) = 7\nz = a(2)", "a(2)",
                 ["a(2) = 42", "if (i==2) a(max(i,1)) = 7"], False),
    "nestedfield": ("i = 2\nd(2)%at = 42\nd(max(i,1))%at = 7\nz = d(2)%at", "d(2)%at",
                    ["d(2)%at = 42", "d(max(i,1))%at = 7"], False),
    "nestedsame": ("i = 2\na(2) = 42\na(max(i,1)) = 7\nz = a(max(i,1))", "a(max(i,1))", ["a(max(i,1)) = 7"], True),
    "nestedread": ("b = 1\na(2) = 42\nn = a(max(b(1),1))\nif (a(max(b(1),1)) == 7) n = 1\nz = a(2)", "a(2)",
                   ["a(2) = 42"], True),
    "nestedcall": ("a(1) = 11\ncall within(a)\nz = a(1)", "a(1)", ["a(1) = 11", "call within(a)"], False),
    "ptrelse": ("i = 1\nx = 11\nif (i==1) then\np => x\np = 22\nend if\nz = x", "x", ["x = 11", "p = 22"], False),
    # The same faults in other forms.
    "whiletest": ("x = 11\ndo while (x < 20)\n  x = 22\nend do\nz = 1", "x", ["x = 11", "x = 22"], False),
    "impliedread": ("x = 11\nread(5,*) (b(x), x=1,3)\nz = x", "x", ["x = 11", "read(5,*) (b(x), x=1,3)"], False),
    "impliedwrite": ("b = 0\na(2) = 22\ni = 1\na(i) = 11\nwrite(*,*) (b(i), i=1,1)\nz = a(i)", "a(i)",
                     ["a(i) = 11", "a(2) = 22"], False),
    "starread": ("x = 11\nread *, x\nz = x", "x", ["x = 11", "read *, x"], False),
    "listed": ("x = 11\nread(5,nml=group)\nz = x", "x", ["x = 11", "read(5,nml=group)"], False),
    "labelled": ("x = 11\ncall counted(x)\nz = x", "x", ["x = 11", "call counted(x)"], False),
    "deeper": ("x = 11\ncall pass(x)\nz = x", "x", ["x = 11", "call pass(x)"], False),
    "inpointer": ("p => x\nx = 11\ncall through(p)\nz = x", "x", ["x = 11", "call through(p)"], False),
    "fromtarget": ("p => x\np = 11\nx = 22\nz = p", "p", ["p = 11", "x = 22"], False),
    "reaim": ("p => x\nx = 5\ni = 6\np = 11\nif (i==1) p => q\nz = p", "p", ["p = 11", "p => q"], False),
    "sequence": ("a(2) = 11\ncall fillarray(a(1))\nz = a(2)", "a(2)", ["a(2) = 11", "call fillarray"], False),
    "shifted": ("w(2) = 11\nr => w(2:3)\nr(1) = 22\nz = w(2)", "w(2)", ["w(2) = 11", "r(1) = 22"], False),
    "sameline": ("x = 11\nx = 22; z = x", "x", ["x = 11", "x = 22; z = x"], False),
    "leftblock": ("i = 1\nx = 5\nblk: block\nif (i==1) exit blk\nx = 11\nend block blk\nz = x", "x",
                  ["x = 5", "x = 11"], False),
    # `j` is not declared, so the facts do not say what sets it. In the first, a compiled run gave the second value.
    "implicitindex": ("a(2) = 42\nj = 1\na(j) = 7\ndo k=1,2\n  z = a(j)\n  j = 2\nend do", "a(j)",
                      ["a(j) = 7", "a(2) = 42"], False),
    "implicitcall": ("a(2) = 42\nj = 1\na(j) = 7\ndo k=1,2\n  z = a(j)\n  call advance(j)\nend do", "a(j)",
                     ["a(j) = 7", "a(2) = 42"], False),
    "implicitshift": ("a(2) = 42\nj = 1\na(j) = 7\nj = 2\nz = a(j)", "a(j)", ["a(j) = 7", "a(2) = 42"], False),
    # What the evidence still settles stays proven.
    "implicitstill": ("a(2) = 42\ni = 1\na(i) = 7\ndo k=1,2\n  z = a(i)\n  j = 2\n  call advance(j)\nend do",
                      "a(i)", ["a(i) = 7"], True),
    "component": ("a(2) = 42\nc%at = 1\na(c%at) = 7\nz = a(c%at)", "a(c%at)", ["a(c%at) = 7"], True),
    "loopstill": ("a(2) = 22\ni = 1\na(i) = 11\ndo k=1,2\n  z = a(i)\n  n = 2\n  call look(i)\nend do", "a(i)",
                  ["a(i) = 11"], True),
    "loopsame": ("i = 1\ndo k=1,2\n  a(i) = 11\n  z = a(i)\n  i = 2\nend do", "a(i)", ["a(i) = 11"], True),
    "lookonly": ("x = 11\ncall look(x)\ncall looks(x)\nz = x", "x", ["x = 11"], True),
    "afterreturn": ("x = 11\ncall never(x)\nz = x", "x", ["x = 11", "call never"], False),
    "otherpointer": ("x = 11\np => n\np = 22\nz = x", "x", ["x = 11"], True),
    "sibling": ("p => x\np => n\nx = 11\nn = 22\nz = x", "x", ["x = 11"], True),
    "nulled": ("x = 11\np => x\nnullify(p)\np => null()\nz = x", "x", ["x = 11"], True),
    "unitread": ("i = 1\nn = 7\nwrite (n,*) i\ncall print(n)\nz = n", "n", ["n = 7"], True),
    "scalarpart": ("a(2) = 11\ncall reply(a(1))\nz = a(2)", "a(2)", ["a(2) = 11"], True),
}
DECLARED = {"chained": "type cell\ninteger :: v\ntype (cell), pointer :: next\nend type cell\ntype (cell), pointer :: c, s",
            "component": "type spot\ninteger :: at\nend type spot\ntype (spot) :: c",
            "nestedfield": "type place\ninteger :: at\nend type place\ntype (place) :: d(3)",
            # A pointer argument needs an explicit interface for the routine it is passed to.
            "inpointer": "interface\nsubroutine through(v)\ninteger, pointer, intent(in) :: v\n"
                         "end subroutine through\nend interface",
            "listed": "namelist /group/ x, n", "shifted": "integer, target :: w(3)\ninteger, pointer :: r(:)"}
#: Routines without IMPLICIT NONE, where a name can be a variable that nothing declares.
IMPLICIT = {"implicitindex", "implicitcall", "implicitshift", "implicitstill"}
CALLED = {
    "advance": _called("advance", "v = 2", "integer, intent(inout) :: v"),
    "reply": _called("reply", "v = 22"),
    "tell": _called("tell", "integer :: n\ncharacter(len=2) :: txt='19'\nread(txt,*,iostat=v) n",
                    "integer :: v"),
    "take": _called("take", "character(len=2) :: txt='19'\nif (txt=='19') read(txt,*) v", "integer :: v"),
    "count": _called("count", "do v=1,2\nend do", "integer :: v"),
    "counted": _called("counted", "do 10 v=1,2\n10 continue", "integer :: v"),
    "pass": _called("pass", "call take(v)\ncall pass2(v)", "integer, intent(inout) :: v"),
    "pass2": _called("pass2", "if (v == 1) call pass(v)", "integer :: v"),
    "through": _called("through", "v = 22", "integer, pointer, intent(in) :: v"),
    "within": _called("within", "integer :: w(3), i\ni = 1\nw(max(i,1)) = 2\ncall fillat(v)", "integer :: v(3)"),
    "fillat": _called("fillat", "integer :: i\ni = 1\nv(max(i,1)) = 22", "integer :: v(3)"),
    "fillarray": _called("fillarray", "v(2) = 22", "integer :: v(3)"),
    "look": _called("look", "integer :: w\nw = v", "integer, intent(in) :: v"),
    "looks": _called("looks", "integer :: w\nw = v\ncall looks2(v)", "integer :: v"),
    "looks2": _called("looks2", "integer :: w\nw = v\nif (w > 11) call looks(v)", "integer :: v"),
    "print": _called("print", "write (v,*) 1", "integer :: v"),
    "never": _called("never", "return\nv = 22", "integer :: v"),
    "returnearly": _called("returnearly", "v = 22\nreturn\nv = 33"),
    "returncond": _called("returncond", "if (v==11) return\nv = 33", "integer, intent(inout) :: v"),
    "returnblock": _called("returnblock", "integer :: k\nv = 22\ndo k=1,2\nif (k==1) then\ncycle\nv = 33\nend if\n"
                           "end do"),
    "unknown": _called("unknown", "call elsewhere(v)", "integer :: v"),
    "fresh": _called("fresh", "return"),
    "link": "subroutine link(r, v)\nimplicit none\ninteger, pointer :: r\ninteger, target :: v\nr => v\n"
            "end subroutine link\n",
    "link2": "subroutine link2(r, v)\nimplicit none\ninteger, pointer :: r\ninteger, target :: v\ncall link(r, v)\n"
             "end subroutine link2\n",
}
GAPS = {
    "outside": ("x = 11\ncall unknown(x)\nz = x", "x", "call"),
    "linked": ("x = 11\ncall link(p, x)\np = 22\nz = x", "x", "pointer"),
    "linkedtwice": ("x = 11\ncall link2(p, x)\np = 22\nz = x", "x", "pointer"),
    "renamed": ("x = 11\nassociate (y => x)\ny = 22\nend associate\nz = x", "x", "pointer"),
    "chained": ("s => c%next\nc%v = 11\nc => c%next\ns%v = 22\nz = c%v", "c%v", "pointer"),
    "picked": ("x = 11\np => pick(x)\np = 22\nz = x", "x", "pointer"),
}


@pytest.fixture(scope="module")
def spots(tmp_path_factory):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus")
    texts = {name: _routine(name, body, DECLARED.get(name, "")) for name, (body, _, _, _) in SPOTS.items()}
    texts.update({name: _routine(name, body, DECLARED.get(name, "")) for name, (body, _, _) in GAPS.items()})
    texts.update({name: texts[name].replace("implicit none\n", "") for name in IMPLICIT})
    folder = tmp_path_factory.mktemp("spots") / "swat"
    return *build(folder, **CALLED, **texts), {**CALLED, **texts}


def _read_at(texts: dict[str, str], name: str) -> int:
    lines = texts[name].splitlines()
    return next((number_ for number_, line in enumerate(lines, 1) if "do while" in line),
                next(number_ for number_, line in enumerate(lines, 1) if line.split("; ")[-1].strip().startswith("z =")))


@pytest.mark.parametrize("name", SPOTS)
def test_what_can_set_the_value_is_listed_and_only_the_settled_is_proven(spots, name):
    index, folder, texts = spots
    _, variable, wanted, proven = SPOTS[name]
    found = value((index, folder), f"{name}.f90:{_read_at(texts, name)}", variable)
    lines = texts[name].splitlines()
    listed = {lines[int(at.rpartition(":")[2]) - 1].strip(): row[1] for at, row in found.set_by(found.first()).items()}
    for text in wanted:
        assert any(text in line for line in listed), (text, listed)
    assert set(listed.values()) == ({"proven"} if proven else {"candidate"}), listed
    assert not found.first().get("not_followed")


@pytest.mark.parametrize("name", GAPS)
def test_what_cannot_be_settled_is_a_gap_and_proves_nothing(spots, name):
    index, folder, texts = spots
    _, variable, kind = GAPS[name]
    found = value((index, folder), f"{name}.f90:{_read_at(texts, name)}", variable)
    assert kind in {gap["gap"] for gap in found.raw["gaps"]}
    assert "proven" not in {row["link"] for row in found.first()["set_by"]}


@pytest.mark.parametrize("name, wanted, dropped", [
    ("returnearly", {"v = 22": "proven"}, {"unreachable": 1}),
    ("reply", {"v = 22": "proven"}, None),
    ("returncond", {"v = 33": "candidate"}, None),
    ("returnblock", {"v = 22": "proven"}, {"unreachable": 1}),
    ("never", {}, {"unreachable": 1})])
def test_only_what_can_run_reaches_the_end_of_a_routine(spots, name, wanted, dropped):
    index, folder, texts = spots
    lines = texts[name].splitlines()
    found = value((index, folder), f"{name}.f90:{len(lines)}", "v")
    here = {lines[int(at.rpartition(":")[2]) - 1]: row[1] for at, row in found.set_by(found.first()).items()
            if at.startswith(f"{name}.f90")}
    assert here == wanted and found.first().get("dropped") == dropped


@pytest.mark.parametrize("subscript, same", [
    ("i", True), ("max(i,1)", True), ("size(b,dim=1)", True), ("c%at", True), ("2_dp", True),
    ("j", False), ("max(j,1)", False), ("b(j)", False), ("nextone(1)", False), ("max(nextone(1),i)", False),
    ("k", False)])
def test_a_subscript_is_the_same_element_only_when_what_it_uses_is_known(spots, subscript, same):
    """Asked of the rule itself, apart from which assignments are found."""
    index, folder, texts = spots
    flow = Flow(PinnedSource.open(index, folder))
    name, element = "implicitstill", (("a", (subscript,)),)
    if subscript == "c%at":
        name = "component"
    lines = texts[name].splitlines()
    first, last = (next(at for at, line in enumerate(lines, 1) if text in line) for text in (") = 7", "z ="))
    scope = flow._scope(name, [])
    loops = [region for region in index.context_at(name, last)[1] if region.kind == "do"]
    assert flow._covers(scope, Definition("assign", name, first, element), Spot(element, name, last), last,
                        loops) is same


def test_an_interface_body_does_not_stand_in_for_the_routine(spots):
    """`inpointer` declares the interface of `through`, and its body is empty. The call must lead to the real one."""
    index, folder, texts = spots
    assert "end interface" in texts["inpointer"]
    assert index.procedure("through").path == "through.f90"
    found = value((index, folder), f"inpointer.f90:{_read_at(texts, 'inpointer')}", "x")
    assert any(row["at"] == "through.f90:4" and row["statement"] == "v = 22" for row in found.steps.values())
    assert {gap["gap"] for gap in found.raw["gaps"]} <= {"pointer"}


def test_what_one_question_leaves_behind_does_not_change_the_next(spots, tmp_path):
    """A source opened once keeps what it read. Every answer must be the one a fresh start gives."""
    index, folder, texts = spots
    asked = [(f"{name}.f90:{_read_at(texts, name)}", {**SPOTS, **GAPS}[name][1])
             for name in ("nested", "ptrchain", "linked", "deeper", "steady", "nestedfield", "nested")]
    fresh = [trace_value(index, folder, *question) for question in asked]
    kept = PinnedSource.open(index, folder)
    assert [trace_value(index, kept, *question) for question in asked] == fresh
    assert [trace_value(index, kept, *question) for question in reversed(asked)] == fresh[::-1]
    # Another version of the source, open at the same time, has its own.
    changed = {**CALLED, "take": _called("take", "integer :: w\nw = v", "integer :: v"),
               "steady": _routine("steady", "x = 11\nx = 12\nz = x")}
    other, where = build(tmp_path / "swat", **{**texts, **changed})
    opened = PinnedSource.open(other, where)
    for name, line, wanted in (("steady", 11, {"steady.f90:10": "proven"}), ("deeper", 11, None)):
        found = Answer(trace_value(other, opened, f"{name}.f90:{line}", "x"))
        assert found.raw == trace_value(other, where, f"{name}.f90:{line}", "x")
        assert wanted is None or {at: row[1] for at, row in found.set_by(found.first()).items()} == wanted
    assert [trace_value(index, kept, *question) for question in asked] == fresh


def test_facts_that_leave_writers_out_are_refused(spots):
    """Format 11 facts have no writer for `a(max(i,1)) = 7`, and nothing in them says so."""
    index, folder, texts = spots
    old = replace(index, provenance=replace(index.provenance, format_version="11"))
    found = trace_value(old, folder, f"nested.f90:{_read_at(texts, 'nested')}", "a(2)")
    assert (found["status"], found["reason"], found["traced"]) == ("uncertain", "facts_incomplete_writers", False)
    assert "nodes" not in found and "swatplus-build" in found["message"]


def test_an_output_argument_loses_what_it_held(spots):
    """`fresh` never sets its INTENT(OUT) argument, which leaves it undefined, not as it was."""
    index, folder, _ = spots
    effect = Flow(PinnedSource.open(index, folder)).may_write
    assert effect("fresh", "v", "") == (True, [])
    assert effect("looks", "v", "") == (False, []) and effect("pass2", "v", "") == (True, [])
    writes, gaps = effect("unknown", "v", "")
    assert not writes and [gap["gap"] for gap in gaps] == ["outside_routine"]


# ---------------------------------------------------------------- real SWAT+

@pytest.fixture(scope="module")
def real():
    if not (REAL_SOURCE and REAL_FACTS and Path(REAL_FACTS).is_file()):
        pytest.skip("set TAMANDUA_TRACE_SOURCE and TAMANDUA_TRACE_FACTS")
    return load_snapshot(Path(REAL_FACTS)), REAL_SOURCE


def statement(found: Answer, text: str, role: str) -> dict:
    return next(row for row in found.steps.values() if text in row["statement"].replace(" ", "") and row["role"] == role)


def test_daily_denitrification(real):
    found = column(real, "hru_nb_day.txt", "denit", depth=4, steps=60, writers=6)
    assert found.first()["path"] == "hnb_d%denit" and found.first()["unit"] == "kg N/ha"
    roles = [row["role"] for row in found.first()["set_by"]]
    assert set(roles) == {"reset", "accumulate"} and {row["link"] for row in found.first()["set_by"]} == {"candidate"}
    add = next(row for row in found.steps.values() if row["procedure"] == "nut_nminrl" and row["role"] == "accumulate"
               and row["sets"] == "hnb_d(j)%denit")
    earlier = found.nodes[add["earlier_value"][0]]
    assert [found.steps[row["step"]]["procedure"] for row in earlier["set_by"]] == ["nut_nminrl", "nut_nminrl"]
    assert "soil1(j)%mn(k)%no3" in statement(found, "wdn=soil1(j)%mn(k)%no3*", "set")["terms"][0]["term"]
    assert "parameters.bsn" in found.raw["pointers"]["dataselector"]["files"]


def test_a_yearly_and_an_average_annual_column(real):
    year = column(real, "hru_nb_yr.txt", "denit", depth=4, steps=30, writers=8)
    first = statement(year, "hnb_y(j)=hnb_y(j)+hnb_m(j)", "accumulate")
    assert first["period_tests"] == {"time%end_mo": "set to 1 if end of month"}
    assert statement(year, "hnb_m(j)=hnb_m(j)+hnb_d(j)", "accumulate")["terms"][0]["via"][0]["function"] == "hruout_nutbal_add"
    average = column(real, "hru_nb_aa.txt", "denit", depth=2, steps=20)
    assert statement(average, "hnb_a(j)=hnb_a(j)/time%yrs_prt", "scale")["terms"][0]["factors"][1] == "/ time%yrs_prt"


def test_daily_and_monthly_water(real):
    day = column(real, "hru_wb_day.txt", "surq_gen", depth=2, steps=20)
    assert [day.steps[row["step"]]["statement"] for row in day.first()["set_by"]] == ["hwb_d(j)%surq_gen = qday"]
    month = column(real, "hru_wb_mon.txt", "perc", depth=4, steps=30)
    assert statement(month, "hwb_m(j)=hwb_m(j)//const", "unchanged")["terms"][0]["via"][0]["operator"] == "//"
    assert statement(month, "hwb_m(j)=hwb_m(j)+hwb_d(j)", "accumulate")
