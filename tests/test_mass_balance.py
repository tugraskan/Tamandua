"""Following a pool through several routines: what is found, and what must stay quiet.

The small tree puts each known defect beside a correct routine that looks like
it. Those tests need the parser. The last group needs SWAT+ dev ``b47b6ff``
(``TAMANDUA_DEV_SOURCE``) and facts built from it (``TAMANDUA_DEV_FACTS``).
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path

import pytest

from tamandua.index import build_source_index, load_snapshot, save_rhs, save_snapshot
from tamandua.index.mass_balance import MIN_BYTES, SECTIONS, main, mass_balance
from tamandua.index.mass_balance_walk import Bounds, covers, factors, parse, paths_in, same_element
from tamandua.index.pinned import PinnedSource

CORPUS = os.environ.get("SWATPLUS_REFERENCE_CORPUS")
DEV_SOURCE, DEV_FACTS = os.environ.get("TAMANDUA_DEV_SOURCE"), os.environ.get("TAMANDUA_DEV_FACTS")


def _corpus_available() -> bool:
    try:
        import swatplus_reference  # noqa: F401
    except ImportError:
        return bool(CORPUS and (Path(CORPUS) / "src").is_dir())
    return True


requires_corpus = pytest.mark.skipif(
    not _corpus_available(), reason="no swatplus-reference-corpus (set SWATPLUS_REFERENCE_CORPUS)")
requires_dev = pytest.mark.skipif(
    not (DEV_SOURCE and Path(DEV_SOURCE).is_dir() and DEV_FACTS and Path(DEV_FACTS).is_file()),
    reason="no SWAT+ dev b47b6ff (set TAMANDUA_DEV_SOURCE and TAMANDUA_DEV_FACTS)")

MODULE = """\
      module pools
        type layer
          real :: n = 0.     !kg N/ha  |nitrogen
          real :: st = 0.    !mm H2O   |water
        end type layer
        type column
          type (layer), dimension(:), allocatable :: ly
        end type column
        type (column), dimension(:), allocatable :: sol
        type budget
          real :: loss = 0.  !kg N/ha  |lost
          real :: gain = 0.  !kg N/ha  |gained
          real :: water = 0. !mm H2O   |drained
        end type budget
        type (budget), dimension(:), allocatable :: bud
        integer :: ihru = 0
        integer :: iplant = 0
        integer :: mode = 0
        integer :: nly = 3
        real :: rate = 0.
        real :: supply = 0.
      end module pools
      module other_pools
        real :: twin = 0.
      end module other_pools
      module more_pools
        real :: twin = 0.
      end module more_pools
"""


def routine(name: str, body: str, arguments: str = "", declare: str = "", uses: str = "use pools") -> str:
    lines = [f"subroutine {name}{f' ({arguments})' if arguments else ''}", *uses.split(";"), "implicit none",
             "integer :: j", "integer :: k", "real :: q", *filter(None, declare.split(";")), *body.strip().splitlines(),
             f"end subroutine {name}", ""]
    return "\n".join(f"      {line.strip()}" if line else "" for line in lines)


ROUTINES = {
    # four levels: shared, by position, by keyword, and a renamed import
    "top": routine("top", "call middle (ihru)\nif (rate > 1.) call middle (2)"),
    "middle": routine("middle", "do k = 1, nly\ncall take (sol(i)%ly(k)%n, amount = rate)\nend do\ncall via_rename (i)",
                      "i", "integer, intent (in) :: i"),
    "take": routine("take", "q = min(amount, pool)\npool = pool - q\ncall post (q)", "pool, amount",
                    "real, intent (inout) :: pool;real, intent (in) :: amount"),
    "post": routine("post", "j = ihru\nbud(j)%loss = bud(j)%loss + flow", "flow", "real, intent (in) :: flow"),
    "via_rename": routine("via_rename", "s(i)%ly(1)%n = s(i)%ly(1)%n + rate", "i", "integer, intent (in) :: i",
                          "use pools, only : s => sol, rate"),
    # a floor on the pool; the lookalike caps the flux first
    "floor_bad": routine("floor_bad", "j = ihru\nq = rate * 2.\nsol(j)%ly(1)%n = max(0.01, sol(j)%ly(1)%n - q)\n"
                         "bud(j)%loss = bud(j)%loss + q"),
    "floor_ok": routine("floor_ok", "j = ihru\nq = min(rate, sol(j)%ly(1)%n)\nsol(j)%ly(1)%n = "
                        "max(0., sol(j)%ly(1)%n - q)\nbud(j)%loss = bud(j)%loss + q"),
    "no_floor": routine("no_floor", "j = ihru\nq = rate\nsol(j)%ly(1)%n = sol(j)%ly(1)%n - q\n"
                        "bud(j)%loss = bud(j)%loss + q"),
    # the budget is posted outside the condition; the lookalike zeroes the flux first
    "guard_bad": routine("guard_bad", "j = ihru\nq = rate\nif (mode == 1) then\nsol(j)%ly(1)%n = sol(j)%ly(1)%n - q\n"
                         "end if\nbud(j)%loss = bud(j)%loss + q"),
    "guard_ok": routine("guard_ok", "j = ihru\nq = 0.\nif (mode == 1) then\nq = rate\n"
                        "sol(j)%ly(1)%n = sol(j)%ly(1)%n - q\nend if\nbud(j)%loss = bud(j)%loss + q"),
    # one flux entered twice in two routines; the lookalikes differ in layer, branch or flux
    "twice": routine("twice", "call add_one\ncall add_two"),
    "add_one": routine("add_one", "j = ihru\nsol(j)%ly(1)%n = sol(j)%ly(1)%n + supply"),
    "add_two": routine("add_two", "sol(ihru)%ly(1)%n = supply + sol(ihru)%ly(1)%n"),
    "two_layers": routine("two_layers", "j = ihru\nsol(j)%ly(1)%n = sol(j)%ly(1)%n + supply\n"
                          "sol(j)%ly(2)%n = sol(j)%ly(2)%n + supply"),
    "two_modes": routine("two_modes", "if (mode == 0) call add_one\nif (mode == 2) call add_two"),
    "two_branches": routine("two_branches", "if (rate > 1.) then\ncall add_one\nelse\ncall add_two\nend if"),
    "new_flux": routine("new_flux", "call add_one\nsupply = rate\ncall add_two"),
    # a total zeroed after it was added to; the lookalike zeroes first
    "late_zero": routine("late_zero", "call give\ncall zero"),
    "early_zero": routine("early_zero", "call zero\ncall give"),
    "zero_other": routine("zero_other", "if (mode == 1) call give\nif (mode == 2) call zero"),
    "give": routine("give", "j = ihru\nbud(j)%gain = bud(j)%gain + rate\nsol(j)%ly(1)%n = sol(j)%ly(1)%n + rate"),
    "zero": routine("zero", "j = ihru\nbud(j)%gain = 0."),
    "else_zero": routine("else_zero", "j = ihru\ndo k = 1, nly\nif (rate > 1.) then\n"
                         "sol(j)%ly(k)%n = sol(j)%ly(k)%n - 1. * rate\nelse\nsol(j)%ly(k)%n = 0.\nend if\nend do"),
    "either_way": routine("either_way", "j = ihru\nif (mode == 1) then\nbud(j)%loss = rate\nelse\n"
                          "bud(j)%loss = 2. * rate\nend if\nsol(j)%ly(1)%n = sol(j)%ly(1)%n - bud(j)%loss"),
    # zeroed for every plant; the lookalike zeroes once, before the loop
    "each_plant": routine("each_plant", "do iplant = 1, 3\ncall early_zero\nend do"),
    "before_plants": routine("before_plants", "call zero\ndo iplant = 1, 3\ncall give\nend do"),
    "each_hru": routine("each_hru", "do ihru = 1, 3\ncall early_zero\nend do"),
    # set, not summed, in a layer loop; the lookalike keeps the bottom layer on purpose
    "last_layer": routine("last_layer", "j = ihru\ndo k = 1, nly\nq = rate * sol(j)%ly(k)%st\n"
                          "sol(j)%ly(k)%n = sol(j)%ly(k)%n - q\nbud(j)%loss = q\nend do"),
    "bottom_only": routine("bottom_only", "j = ihru\ndo k = 1, nly\nq = rate * sol(j)%ly(k)%st\n"
                           "sol(j)%ly(k)%n = sol(j)%ly(k)%n - q\nif (k == nly) bud(j)%loss = q\nend do"),
    # the whole supply to each layer; the lookalikes use it up or split it
    "every_layer": routine("every_layer", "j = ihru\ndo k = 1, nly\nsol(j)%ly(k)%n = sol(j)%ly(k)%n + supply\nend do"),
    "used_up": routine("used_up", "j = ihru\nq = supply\ndo k = 1, nly\nsol(j)%ly(k)%n = sol(j)%ly(k)%n + q\n"
                       "q = 0.\nend do"),
    "one_layer": routine("one_layer", "j = ihru\ndo k = 1, nly\nif (k == 2) sol(j)%ly(k)%n = sol(j)%ly(k)%n + supply\n"
                         "end do"),
    # a guarded return between the pool and its budget
    "leaves": routine("leaves", "j = ihru\nq = rate\nsol(j)%ly(1)%n = sol(j)%ly(1)%n - q\nif (q < 0.1) return\n"
                      "bud(j)%loss = bud(j)%loss + q"),
    # the same word is another number by the time the budget is posted
    "reused": routine("reused", "j = ihru\nq = rate\nsol(j)%ly(1)%n = sol(j)%ly(1)%n - q\nq = 5.\n"
                      "bud(j)%loss = bud(j)%loss + q"),
    # two locals called q in two routines are two numbers
    "same_word": routine("same_word", "q = rate\nsol(ihru)%ly(1)%n = sol(ihru)%ly(1)%n - q\ncall own_word"),
    "own_word": routine("own_word", "q = supply\nbud(ihru)%loss = bud(ihru)%loss + q"),
    "between": routine("between", "j = ihru\nq = rate * sol(j)%ly(2)%n\nsol(j)%ly(2)%n = sol(j)%ly(2)%n - q\n"
                       "sol(j)%ly(1)%n = sol(j)%ly(1)%n + 0.5 * q"),
    "mixed_units": routine("mixed_units", "j = ihru\nsol(j)%ly(1)%n = sol(j)%ly(1)%n - rate\n"
                           "bud(j)%water = bud(j)%water + rate"),
    "wrong_mode": routine("wrong_mode", "if (mode == 1) call only_two"),
    "only_two": routine("only_two", "select case (mode)\ncase (2)\nsol(1)%ly(1)%n = sol(1)%ly(1)%n + rate\nend select"),
    "loop_a": routine("loop_a", "call loop_b"),
    "loop_b": routine("loop_b", "sol(1)%ly(1)%n = sol(1)%ly(1)%n + rate\ncall loop_a"),
    "expression": routine("expression", "call change_it ((sol(1)%ly(1)%n))"),
    "change_it": routine("change_it", "x = x + 1.", "x", "real :: x"),
    "both_ways": routine("both_ways", "call sees_two (sol(1)%ly(1)%n)"),
    "sees_two": routine("sees_two", "x = x + rate\nsol(1)%ly(1)%n = sol(1)%ly(1)%n - rate", "x", "real, intent (inout) :: x"),
    "pointed": routine("pointed", "p => sol(1)\np%ly(1)%n = 0.", declare="type (column), pointer :: p"),
    "unclear": routine("unclear", "twin = twin + 1.", uses="use other_pools;use more_pools"),
    "far": routine("far", "call unclear_twin"),
    "unclear_twin": routine("unclear_twin", "twin = twin + 1.", uses="use other_pools"),
}


TAKE, POST = "sol(1)%ly(1)%n = sol(1)%ly(1)%n - q", "bud(1)%loss = bud(1)%loss + q"
TAKE_K, TAKE_ABOVE = "sol(1)%ly(k)%n = sol(1)%ly(k)%n - q", "sol(1)%ly(k-1)%n = sol(1)%ly(k-1)%n - q"
GUARDED = f"if (mode == 1) then\n{TAKE}\nend if\n{POST}"
ARRAY = f"if (mode == 1) then\n{TAKE}\nend if\n{POST}".replace("- q", "- f(k)").replace("+ q", "+ f(k)")
INNER = "contains\nsubroutine inner\nq = rate\nend subroutine inner"
LONE = INNER.replace("inner", "lone_inner")

#: The removal is skipped unless mode is 1. Is the amount posted then still 0?
ZERO_LOST = {
    "stale_zero": f"q = 0.\nq = rate\n{GUARDED}",
    "hidden_zero": f"q = 0.\nif (mode == 2) q = rate\n{GUARDED}",
    "real_guard": f"q = 0.\nif (rate > 1.) q = rate\n{GUARDED}",
    "switch_moved": f"q = 0.\nif (mode == 1) q = rate\nmode = 0\n{GUARDED}",
    "one_of_two": f"q = 0.\nif (mode == 1 .or. rate > 1.) q = rate\n{GUARDED}",
    "budget_skipped": f"q = 0.\nq = rate\n{TAKE}\nif (mode == 1) {POST}",
    "budget_is_flux": "bud(1)%loss = 0.\nbud(1)%loss = rate\nif (mode == 1) sol(1)%ly(1)%n = sol(1)%ly(1)%n - bud(1)%loss",
    "index_moved": f"k = 1\nf(k) = 0.\nk = 2\n{ARRAY}",
    "other_zeroed": f"k = 2\nf(1) = 0.\n{ARRAY.replace('f(k)', 'f(2)')}",
    "called_since": f"supply = 0.\ncall resupply\n{GUARDED}".replace("- q", "- supply").replace("+ q", "+ supply"),
    "contained_since": f"q = 0.\ncall lone_inner\n{GUARDED}\n{LONE}",
    # two routines each contain an `inner`, so which one is called is not settled
    "unsettled_since": f"q = 0.\ncall inner\n{GUARDED}\n{INNER}",
    "unknown_since": f"q = 0.\ncall elsewhere (q)\n{GUARDED}",
}
ZERO_KEPT = {
    "same_test_twice": f"q = 0.\nif (mode == 1) q = rate\n{GUARDED}",
    "stricter_test": f"q = 0.\nif (mode == 1 .and. rate > 1.) q = rate\n{GUARDED}",
    "zero_again": f"q = 0.\nif (rate > 1.) q = 0.\nq = 0.5 * q\n{GUARDED}",
    "zeroed_late": f"q = 0.\nq = rate\nq = 0.\n{GUARDED}",
    "whole_array": f"f = 0.\nk = 1\nk = 2\n{ARRAY}",
    "set_with_budget": f"q = 0.\nif (mode == 1) then\nq = rate\n{POST}\nend if\n{TAKE}",
    "unknown_apart": f"q = 0.\ncall elsewhere (rate)\n{GUARDED}",
    "call_in_branch": "q = 0.\nif (mode == 1) then\ncall inner\n" + GUARDED.split("\n", 1)[1] + f"\n{INNER}",
}
LAYER_AGAIN = {
    "shifted": f"k = 1\nq = rate\n{TAKE_K}\nk = 2\n{TAKE_ABOVE}",
    "shifted_in_branch": f"k = 1\nq = rate\n{TAKE_K}\nif (rate > 1.) k = 2\n{TAKE_ABOVE}",
}
LAYER_APART = {
    "steady_layers": f"k = 2\nq = rate\n{TAKE_K}\n{TAKE_ABOVE}",
    "layers_in_loop": f"q = rate\ndo k = 2, nly\n{TAKE_K}\n{TAKE_ABOVE}\nend do",
    "other_column": f"k = 1\nq = rate\n{TAKE_K}\nk = 2\n{TAKE_ABOVE.replace('sol(1)', 'sol(2)')}",
    "shifted_first": f"k = 1\nk = 2\nq = rate\n{TAKE_K}\n{TAKE_ABOVE}",
}
TAKE_TWO = TAKE.replace("ly(1)", "ly(2)")
POSTED_AGAIN = {
    "double_post": (f"q = rate\n{TAKE}\n{POST}\n{POST}", "2", "1"),
    "double_call": (f"q = rate\n{TAKE}\ncall post_it (q)\ncall post_it (q)", "2", "1"),
    "post_first": (f"q = rate\n{POST}\n{POST}\n{TAKE}", "2", "1"),
    "one_statement": (f"q = rate\n{TAKE}\n{POST} + q", "2", "1"),
    "split_and_whole": (f"q = rate\n{TAKE}\n{POST.replace('+ q', '+ 0.5 * q')}\n{POST.replace('+ q', '+ 0.5 * q')}\n{POST}",
                        "2.0", "1"),
    "branch_and_after": (f"q = rate\n{TAKE}\nif (rate > 1.) {POST}\n{POST}", "2", "1"),
    "maybe_erased": (f"q = rate\n{TAKE}\n{POST}\nif (rate > 1.) bud(1)%loss = 0.\n{POST}", "2", "1"),
    "transfer_twice": (f"q = rate\n{TAKE}\n{TAKE_TWO.replace('- q', '+ q')}\n{POST}\n{POST}", "2", "1"),
    "budget_shifted": (f"q = rate\n{TAKE}\nk = 1\n{POST.replace('(1)', '(k)')}\nk = 2\n{POST.replace('(1)', '(k-1)')}",
                       "2", "1"),
}
POSTED_RIGHT = {
    "one_post": f"q = rate\n{TAKE}\n{POST}",
    "two_elements": f"q = rate\n{TAKE}\n{POST}\n{POST.replace('(1)', '(2)')}",
    "two_budgets": f"q = rate\n{TAKE}\n{POST}\n{POST.replace('loss', 'gain')}",
    "post_either": f"q = rate\n{TAKE}\nif (rate > 1.) then\n{POST}\nelse\n{POST}\nend if",
    "post_by_mode": f"q = rate\n{TAKE}\nif (mode == 1) {POST}\nif (mode == 2) {POST}",
    "post_by_layer": f"q = rate\n{TAKE}\ndo k = 1, nly\nif (k == 1) then\n{POST}\nelse if (k == 2) then\n{POST}\nend if\nend do",
    "halves": f"q = rate\n{TAKE}\n{POST.replace('+ q', '+ 0.5 * q')}\n{POST.replace('+ q', '+ 0.5 * q')}",
    "unequal_parts": f"q = rate\n{TAKE}\n{POST.replace('+ q', '+ 0.8 * q')}\n{POST.replace('+ q', '+ 0.2 * q')}",
    "two_layers_posted": f"q = rate\n{TAKE}\n{POST}\n{TAKE_TWO}\n{POST}",
    "two_layer_loops": f"do k = 1, nly\n{TAKE_K}\n{POST}\nend do\ndo j = 1, nly\n{TAKE_K}\n{POST}\nend do".replace(
        "- q", "- rate").replace("+ q", "+ rate"),
    "taken_in_loop": f"q = rate\ndo k = 1, 2\n{TAKE_K}\nend do\n{POST}\n{POST}",
    "erased": f"q = rate\n{TAKE}\n{POST}\nbud(1)%loss = 0.\n{POST}",
    "new_amount": f"q = rate\n{TAKE}\n{POST}\nq = supply\n{POST}",
    "taken_back": f"q = rate\n{TAKE}\n{POST}\n{POST.replace('+ q', '- q')}\n{POST}",
}
for name, text in {**ZERO_LOST, **ZERO_KEPT, **LAYER_AGAIN, **LAYER_APART, **POSTED_RIGHT,
                   **{name: row[0] for name, row in POSTED_AGAIN.items()}}.items():
    assert name not in ROUTINES
    ROUTINES[name] = routine(name, text, declare="real, dimension(3) :: f")
ROUTINES["resupply"] = routine("resupply", "supply = rate")
ROUTINES["post_it"] = routine("post_it", POST.replace("+ q", "+ v"), "v", "real, intent (in) :: v")


def build(folder: Path, routines: dict[str, str]):
    (folder / "src").mkdir(parents=True)
    for name, text in {"pools": MODULE, **routines}.items():
        (folder / "src" / f"{name}.f90").write_text(text, encoding="utf-8", newline="\n")
    index = build_source_index(folder, Path(CORPUS) if CORPUS else None)
    return index, PinnedSource.open(index, folder)


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus")
    return build(tmp_path_factory.mktemp("balance") / "swat", ROUTINES)


def follow(tree, root: str, pool: str = "sol%ly%n", budgets=("bud",), **more):
    return mass_balance(*tree, root, pool, budgets=budgets, limit=500, **more)


def kinds(report) -> set[str]:
    return set(report["finding_kinds"])


# ------------------------------------------------------- needs no parser

@pytest.mark.parametrize("left, right, answer", [
    ("m::sol(m::i)%ly(1)%n", "m::sol(m::i)%ly(1)%n", "same"),
    ("m::sol(m::i)%ly(1)%n", "m::sol(m::i)%ly(2)%n", "different"),
    ("m::sol(1)%ly(k@do3#v1)%n", "m::sol(1)%ly(k@do3#v1-1)%n", "different"),
    ("m::sol(1)%ly(k@do3#v1)%n", "m::sol(1)%ly(k@do9#v1)%n", "unknown"),
    ("m::sol(1)%ly(k@do3#v1)%n", "m::sol(1)%ly(1)%n", "unknown"),
    ("m::sol(?i#v1)%n", "m::sol(?i#v1)%n", "unknown"),
    ("m::sol%n", "m::sol(1)%n", "unknown"),
    ("m::sol(1)%n", "m::sol(1)%p", "different"),
])
def test_elements_are_told_apart_only_when_the_text_settles_it(left, right, answer):
    assert same_element(left, right) == same_element(right, left) == answer


def test_a_moved_subscript_settles_nothing():
    one, two = "m::sol(1)%ly(m::k)%n", "m::sol(1)%ly(m::k-1)%n"
    assert same_element(one, two, {"m::k"}) == same_element(one, one, {"m::k"}) == "unknown"
    assert same_element(one, "m::sol(2)%ly(m::k-1)%n", {"m::k"}) == "different"
    assert same_element(one, two, {"m::other"}) == "different" and same_element(one, one, {"m::other"}) == "same"


def test_a_whole_array_or_record_covers_its_elements():
    assert covers("m::a", "m::a(1)%n") and covers("m::a(:)%n", "m::a(m::i)%n") and covers("m::a(1)", "m::a(1)%n")
    assert not covers("m::a(1)%n", "m::a(2)%n") and not covers("m::a(1)%n", "m::a(1)")
    assert not covers("m::a", "m::ab") and not covers("?a#v0", "?a#v0")


def test_a_term_is_numbers_times_everything_else():
    assert factors(".8 * a%n * 2.") == factors("2.*(a%n*0.8)") or factors(".8 * a%n * 2.").coefficient == Decimal("1.6")
    assert factors("(a + b)").parts == ("a + b",) and factors("x**2 * 3.").parts == ("x**2",)
    assert factors("1.e-3 * q").coefficient == Decimal("0.001")
    assert parse("max(m::a, 1)") is None
    assert paths_in("max(m::a%n, q#v3) * m::b(m::i)%c") == {"m::a%n", "q#v3", "m::b%c", "m::i"}


@pytest.mark.parametrize("bad", [{"depth": -1}, {"visits": 0}, {"fanout": 10**9}, {"work": "9"}])
def test_bounds_are_checked(bad):
    with pytest.raises(ValueError):
        Bounds(**bad)


# --------------------------------------------------------- the walk

@requires_corpus
def test_a_pool_is_followed_through_position_keyword_and_rename(tree):
    found = follow(tree, "top")
    names = [(row["depth"], row["procedure"]) for row in found["calls"]]
    assert names == [(0, "top"), (1, "middle"), (2, "take"), (3, "post"), (2, "via_rename"),
                     (1, "middle"), (2, "take"), (3, "post"), (2, "via_rename")]
    take = found["calls"][2]
    assert [(row["dummy"], row["by"], row["relation"]) for row in take["carried_by"]] == [("pool", "position", "same")]
    assert take["changes_it_as"] == ["pool"] and found["calls"][4]["changes_it_as"] == ["s%ly%n"]
    # Each call site keeps its own HRU, so the two walks are never merged.
    (taken,) = [row for row in found["changes"] if row["statement"] == "pool = pool - q"]
    assert taken["element"] == "pools::sol(pools::ihru)%ly(k@do8#v1)%n"
    assert [row["element"] for row in taken["also_in_visits"]] == ["pools::sol(2)%ly(k@do8#v5)%n"]
    assert taken["source_lines"] == ["      pool = pool - q"] and taken["at"].startswith("take.f90:")
    # `q` in take is `flow` in post: one flux under two names, three calls down.
    assert {(row["basis"], row["pool"]["at"].split(":")[0], row["budget"]["at"].split(":")[0]) for row in found["pairs"]
            } == {("same_flux", "take.f90", "post.f90")}


@requires_corpus
def test_two_locals_with_one_name_are_two_numbers(tree):
    found = follow(tree, "same_word")
    assert found["pairs"] == [] and "no_budget_update" in kinds(found)
    changed = follow(tree, "reused")
    assert [row["basis"] for row in changed["pairs"] if row["basis"] != "shared_variables"] == [
        "same_text_but_changed_between"]
    assert "no_budget_update" in kinds(changed)


@requires_corpus
def test_a_value_passed_as_an_expression_is_a_copy(tree):
    found = follow(tree, "expression", budgets=())
    assert found["changes"] == [] and any(row["gap"] == "no_change" for row in found["gaps"])


@requires_corpus
def test_one_value_under_two_names_is_a_gap(tree):
    assert any(row["gap"] == "two_names" for row in follow(tree, "both_ways")["gaps"])


@requires_corpus
def test_a_pointer_is_reported_and_not_followed(tree):
    found = follow(tree, "pointed", budgets=())
    assert found["changes"] == [] and any(row["gap"] == "alias" for row in found["gaps"])


# ------------------------------------------- each defect and its lookalikes

@requires_corpus
@pytest.mark.parametrize("kind, defect, lookalikes", [
    ("bounded_change", "floor_bad", ["no_floor"]),
    ("conditions_differ", "guard_bad", ["guard_ok", "no_floor", "either_way"]),
    ("repeated_entry", "twice", ["two_layers", "two_modes", "two_branches", "new_flux"]),
    ("reset_after_update", "late_zero", ["early_zero", "zero_other", "else_zero"]),
    ("reset_each_pass", "each_plant", ["before_plants", "each_hru", "early_zero"]),
    ("overwritten_each_pass", "last_layer", ["bottom_only"]),
    ("repeated_in_loop", "every_layer", ["used_up", "one_layer"]),
    ("exit_between", "leaves", ["no_floor"]),
    ("no_budget_update", "every_layer", ["no_floor", "guard_ok"]),
])
def test_a_defect_is_found_and_its_lookalike_is_not(tree, kind, defect, lookalikes):
    found = follow(tree, defect)
    (row, *_) = [row for row in found["findings"] if row["kind"] == kind]
    assert row["status"] == "candidate" and row["why"]
    assert all(place["values"] and ":" in place["at"] for place in row["inspect"])
    for name in lookalikes:
        report = follow(tree, name)
        assert report["changes"] and kind not in kinds(report), name


@requires_corpus
@pytest.mark.parametrize("name", ZERO_LOST)
def test_an_earlier_zero_does_not_hide_an_amount_set_since(tree, name):
    found = follow(tree, name)
    (row,) = [row for row in found["findings"] if row["kind"] == "conditions_differ"]
    assert not any("zero_when_skipped" in pair for pair in found["pairs"])
    if name != "other_zeroed":  # there the zero went to another element, so none applies
        assert row["zeroed_at"].startswith(f"{name}.f90:") and row["may_change_after_zero"]


@requires_corpus
@pytest.mark.parametrize("name", ZERO_KEPT)
def test_an_amount_still_zero_when_a_side_is_skipped_stays_quiet(tree, name):
    found = follow(tree, name)
    assert "conditions_differ" not in kinds(found)
    assert any(pair.get("zero_when_skipped") for pair in found["pairs"])


@requires_corpus
def test_a_moved_index_can_reach_the_same_layer(tree):
    for name in LAYER_AGAIN:
        (row,) = [row for row in follow(tree, name)["findings"] if row["kind"] == "repeated_entry"]
        assert row["same_element"] == "unknown", name
    for name in LAYER_APART:
        report = follow(tree, name)
        assert len(report["changes"]) == 2 and "repeated_entry" not in kinds(report), name


@requires_corpus
@pytest.mark.parametrize("name", POSTED_AGAIN)
def test_a_flux_posted_more_often_than_it_moves_is_a_candidate(tree, name):
    _, posted, moved = POSTED_AGAIN[name]
    (row,) = [row for row in follow(tree, name)["findings"] if row["kind"] == "repeated_entry"]
    assert (row["repeats"], row["times_posted"], row["times_moved"], row["status"]) == ("budget", posted, moved, "candidate")
    assert row["same_element"] == ("unknown" if name == "budget_shifted" else "same")


@requires_corpus
@pytest.mark.parametrize("name", POSTED_RIGHT)
def test_posts_that_each_have_their_own_reason_stay_quiet(tree, name):
    report = follow(tree, name)
    assert [row for row in report["changes"] if row["role"] == "budget"]
    assert not [row for row in report["findings"] if row.get("repeats") == "budget"]


@requires_corpus
def test_a_capped_flux_weakens_the_floor(tree):
    (row,) = [row for row in follow(tree, "floor_ok")["findings"] if row["kind"] == "bounded_change"]
    assert "already limits the flux" in row["weaker_because"]


@requires_corpus
def test_a_flux_zeroed_first_explains_the_missing_condition(tree):
    (row,) = [row for row in follow(tree, "guard_ok")["pairs"] if row["basis"] == "same_flux"]
    assert row["zero_when_skipped"].startswith("guard_ok.f90:")


@requires_corpus
def test_a_transfer_keeps_both_layers_and_the_fraction(tree):
    (row,) = follow(tree, "between")["transfers"]
    assert row["from"][0]["element"].endswith("%ly(2)%n") and row["to"][0]["element"].endswith("%ly(1)%n")
    assert row["coefficients"] == {"pool": "1", "others": ["0.5"]} and row["status"] == "candidate"


@requires_corpus
def test_units_are_compared_and_never_converted(tree):
    (row,) = [row for row in follow(tree, "mixed_units")["pairs"] if row["basis"] == "same_flux"]
    assert row["units"] == "differ" and "not proof" in row["evidence"]


@requires_corpus
def test_a_branch_this_call_cannot_take_is_marked(tree):
    found = follow(tree, "wrong_mode", budgets=())
    assert "mode" in found["changes"][0]["cannot_run_here"] and found["findings"] == []


# ---------------------------------------------- incomplete and ambiguous

@requires_corpus
def test_cycles_and_limits_stop_the_walk_and_say_so(tree):
    found = follow(tree, "loop_a", budgets=())
    assert found["walk"]["stopped_by"] == {"cycle": 1} and not found["walk"]["complete"]
    for bounds, stop in ((Bounds(depth=1), "depth"), (Bounds(visits=2), "visits"), (Bounds(fanout=1), "fanout"),
                         (Bounds(work=1), "work")):
        cut = follow(tree, "top", bounds=bounds)
        assert stop in cut["walk"]["stopped_by"] and any(row["gap"] == stop for row in cut["gaps"])
    chosen = follow(tree, "top", only=("middle",))
    assert {row["procedure"] for row in chosen["calls"]} == {"top", "middle"}
    (row,) = [row for row in chosen["gaps"] if row["gap"] == "not_selected"]
    assert row["callees"] == ["take", "via_rename"]


@requires_corpus
def test_a_missing_budget_says_when_the_walk_was_cut(tree):
    found = follow(tree, "top", only=("middle", "take"))
    (row, *_) = [row for row in found["findings"] if row["kind"] == "no_budget_update"]
    assert row["walk_was_cut"] is True


@requires_corpus
def test_names_that_are_not_settled_are_not_guessed(tree):
    assert follow(tree, "unclear", "twin", ())["reason"] == "unresolved_name"
    far = follow(tree, "far", "twin", ())
    assert far["reason"] == "ambiguous_name" and sorted(far["modules"]) == ["more_pools", "other_pools"]
    chosen = follow(tree, "far", "twin", (), module="other_pools")
    assert chosen["pool"]["means"] == "other_pools::twin" and len(chosen["changes"]) == 1
    assert follow(tree, "far", "twin", (), module="more_pools")["changes"] == []
    assert follow(tree, "top", "sol%ly%zinc")["reason"] == "component_missing"
    assert follow(tree, "nowhere")["reason"] == "unknown_procedure"
    assert follow(tree, "top", "nothing")["reason"] == "unknown_variable"


@requires_corpus
def test_source_edited_after_the_facts_is_refused(tmp_path):
    index, _ = build(tmp_path / "swat", {"give": ROUTINES["give"]})
    assert mass_balance(index, tmp_path / "swat", "give", "sol%ly%n")["status"] == "reported"
    path = tmp_path / "swat" / "src" / "give.f90"
    path.write_text(path.read_text(encoding="utf-8") + "! later\n", encoding="utf-8")
    stale = mass_balance(index, tmp_path / "swat", "give", "sol%ly%n")
    assert (stale["status"], stale["reason"]) == ("uncertain", "stale_facts") and "changes" not in stale
    assert mass_balance(index, None, "give", "sol%ly%n")["reason"] == "source_not_supplied"


@requires_corpus
@pytest.mark.parametrize("more", [{"limit": 0}, {"offset": 1}, {"section": "none"}, {"max_bytes": 5}, {"only": ("a b",)}])
def test_a_malformed_request_is_refused(tree, more):
    with pytest.raises(ValueError):
        mass_balance(*tree, "top", "sol%ly%n", **more)


@requires_corpus
def test_a_large_answer_is_cut_and_counted(tree):
    whole = follow(tree, "top")
    cut = follow(tree, "top", max_bytes=MIN_BYTES)
    assert len(json.dumps(whole, indent=1)) > MIN_BYTES >= len(json.dumps(cut, indent=1))
    trimmed = [name for name in SECTIONS if cut["counts"][name].get("cut_to_fit")]
    assert trimmed
    for name in trimmed:
        count = cut["counts"][name]
        assert count["shown"] == len(cut[name]) and count["shown"] + count["omitted"] == count["total"]
        rest = follow(tree, "top", section=name, offset=count["next_offset"])
        assert cut[name] + rest[name] == whole[name]


@requires_corpus
def test_the_command_answers_in_json(tree, tmp_path, capsys):
    index, pinned = tree
    folder = tmp_path / "swat"
    index, _ = build(folder, {"give": ROUTINES["give"]})
    facts = tmp_path / "swatplus-facts.json"
    save_snapshot(index, facts)
    save_rhs(index, tmp_path / "swatplus-rhs.json")
    asked = ["give", "--pool", "sol%ly%n", "--budget", "bud", "--facts", str(facts), "--source", str(folder)]
    assert main(asked) == 0
    assert json.loads(capsys.readouterr().out)["pairs"][0]["basis"] == "same_flux"
    assert main([*asked, "--out", str(tmp_path / "out" / "a.json")]) == 0
    assert json.loads((tmp_path / "out" / "a.json").read_text(encoding="utf-8"))["status"] == "reported"
    with pytest.raises(SystemExit) as stopped:
        main([*asked, "--limit", "0"])
    assert stopped.value.code == 2


# ------------------------------------------------------------- SWAT+ dev

@pytest.fixture(scope="module")
def dev():
    index = load_snapshot(Path(DEV_FACTS))
    if index.provenance.source_fingerprint != "838f3a74bcbf822b677a1ea754708e76":
        pytest.skip("TAMANDUA_DEV_FACTS is not SWAT+ dev b47b6ff")
    return index, PinnedSource.open(index, Path(DEV_SOURCE))


def places(report, kind: str) -> set[tuple[str, ...]]:
    return {tuple(item["at"] for item in row["statements"]) for row in report["findings"] if row["kind"] == kind}


@requires_dev
def test_dev_nitrogen_and_phosphorus_residue_totals_are_zeroed_after_use(dev):
    found = follow(dev, "hru_control", "soil1%mn%no3", ("hnb_d",), only=("rsd_decomp", "nut_nminrl"))
    assert places(found, "reset_after_update") == {("nut_nminrl.f90:87", "rsd_decomp.f90:126"),
                                                   ("nut_nminrl.f90:88", "rsd_decomp.f90:127")}
    assert places(found, "bounded_change") == {("nut_nminrl.f90:203", "nut_nminrl.f90:205")}
    assert ("nut_nminrl.f90:189",) in places(found, "no_budget_update")
    # The denitrification budget has fewer conditions, but its flux is zeroed first.
    (denit,) = [row for row in found["pairs"] if row["pool"]["at"] == "nut_nminrl.f90:203"]
    assert denit["zero_when_skipped"] == "nut_nminrl.f90:196" and not places(found, "conditions_differ")


@requires_dev
def test_dev_uptake_is_zeroed_for_every_plant(dev):
    found = follow(dev, "hru_control", "soil1%mn%no3", ("hnb_d%nuptake",),
                   only=("pl_grow", "pl_biomass_gro", "pl_nup"))
    assert [row["procedure"] for row in found["calls"]] == ["hru_control", "pl_grow", "pl_biomass_gro", "pl_nup"]
    (row,) = [row for row in found["findings"] if row["kind"] == "reset_each_pass"]
    assert row["loop"].startswith("pl_grow.f90:27 ")


@requires_dev
def test_dev_water_keeps_layers_and_calls_apart(dev):
    found = follow(dev, "swr_percmain", "soil%phys%st", ("latq", "qtile", "sepbtm"))
    assert {row["procedure"] for row in found["calls"]} >= {"swr_percmacro", "swr_percmicro", "swr_satexcess"}
    assert {row["budget"]["at"] for row in found["pairs"] if row["basis"] == "same_flux"} == {
        "swr_percmain.f90:122", "swr_percmain.f90:124", "swr_percmain.f90:125"}
    assert places(found, "repeated_in_loop") == {("swr_percmain.f90:100",)}


@requires_dev
def test_dev_phosphorus_conditions(dev):
    found = follow(dev, "hru_control", "soil1%mp%lab", ("hnb_d",), only=("nut_pminrl", "nut_pminrl2"))
    assert places(found, "conditions_differ") == {("nut_pminrl2.f90:159", "nut_pminrl2.f90:166")}


@requires_dev
def test_dev_carbon_goes_through_a_contained_routine(dev):
    found = follow(dev, "hru_control", "soil1%meta%c", ("hrc_d", "hsc_d"),
                   only=("cbn_rsd_transfer", "partition_rsd", "cbn_zhang2"))
    (added,) = [row for row in found["changes"] if row["at"] == "cbn_rsd_transfer.f90:120"]
    assert added["occurrences"] == 2 and added["element"].startswith(
        "organic_mineral_mass_module::soil1(hru_module::ihru)%meta(k@do69#v")
    assert added["fluxes"][0]["component_taken"] == "%c" and "%abg%c" in added["fluxes"][0]["means"]
    assert places(found, "overwritten_each_pass") == {("cbn_zhang2.f90:949",)}
