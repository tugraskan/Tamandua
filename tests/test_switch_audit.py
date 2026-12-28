"""The switch audit: what counts as a switch, and what a branch may claim.

The first group needs nothing. The rest build a small source tree with the
parser. The last reads the pinned SWAT+ dev checkout when SWATPLUS_AUDIT_SOURCE
and SWATPLUS_AUDIT_FACTS name it and its facts.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tamandua.index import build_source_index, save_rhs, save_snapshot
from tamandua.index.layouts_cli import _load
from tamandua.index.pinned import PinnedSource
from tamandua.index.switch_audit import as_text, switch_audit, switch_detail
from tamandua.index.switch_branches import _cells_of, _one, describe, mentions, read_condition
from tamandua.index.switches import switch_report
from tamandua.index.verify_cli import main

CORPUS = os.environ.get("SWATPLUS_REFERENCE_CORPUS")
DEV, DEV_FACTS = os.environ.get("SWATPLUS_AUDIT_SOURCE"), os.environ.get("SWATPLUS_AUDIT_FACTS")


def _corpus_available() -> bool:
    try:
        import swatplus_reference  # noqa: F401
    except ImportError:
        return bool(CORPUS and (Path(CORPUS) / "src").is_dir())
    return True


requires_corpus = pytest.mark.skipif(
    not _corpus_available(), reason="no swatplus-reference-corpus (set SWATPLUS_REFERENCE_CORPUS)")
requires_dev = pytest.mark.skipif(not (DEV and DEV_FACTS), reason="no pinned SWAT+ dev checkout and facts "
                                  "(set SWATPLUS_AUDIT_SOURCE and SWATPLUS_AUDIT_FACTS)")

MODULE = """\
      module ctl_module
        type inner
          integer :: deep = 0
        end type inner
        type controls
          character(len=8) :: name = ""   !! a label
          integer :: mode = 0      !! method code
                                   !!   0 = first
                                   !!   1 = second
          integer :: modes = 0     !! 0 = curve; 1 = green (reserved,
                                   !! not ready), 2 = third
          integer :: limit = 5     !! largest count allowed
          integer :: bare = 1      !! 0 slow method
                                   !! 1 fast method
          integer :: silent = 0
          integer :: idle = 0      !! not used
          integer :: lied = 0      !! not used
          integer :: days = 0      !! 30 days is usual
          integer :: list(3) = 0   !! 0 = off
          real :: rate = 0.
          type (inner) :: sub
        end type controls
        type (controls) :: ctl
      end module ctl_module
"""
WORK = """\
      subroutine work (j, x)
        use ctl_module
        implicit none
        integer, intent (in) :: j
        real, intent (inout) :: x
        integer :: k
        if (ctl%mode == 1 .and. x > 0.) then
          call step
          do k = 1, 3
            if (x > 2.) call step
          end do
          x = x +   &
              1.
        else if (.not. (ctl%mode == 2)) then
          x = 3.
        else
          x = 4.
        end if
        if (ctl%mode > 0) x = 5.
        if (ctl%limit > 3) x = 6.
        if (ctl%silent == 4 .or. x < 0.) x = 7.
        if (ctl%lied /= 0) return
        x = 8.
        if (ctl%bare == 1) then
          if (ctl%bare == 0) x = 9.
        end if
      end subroutine work
"""
PICK = """\
      subroutine pick (x)
        use ctl_module, only: chosen => ctl
        implicit none
        real, intent (inout) :: x
        integer, parameter :: own = 9
        select case (chosen%modes)
        case (0)
        case (1:2, 7)
          x = 1.
          return
        case (own)
          x = 2.
        case default
          x = 3.
        end select
        chosen%modes = 2
      end subroutine pick
"""
STEP = """\
      subroutine step
        use ctl_module, only: controls
        implicit none
        type (controls) :: ctl
        if (ctl%mode == 77) ctl%mode = 78
      end subroutine step
"""
TREE = {"ctl_module.f90": MODULE, "work.f90": WORK, "pick.f90": PICK, "step.f90": STEP}


def build(folder: Path, **changed: str):
    (folder / "src").mkdir(parents=True)
    for name, text in {**TREE, **{f"{name}.f90": text for name, text in changed.items()}}.items():
        (folder / "src" / name).write_text(text, encoding="utf-8", newline="\n")
    return build_source_index(folder, Path(CORPUS) if CORPUS else None), folder


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus")
    return build(tmp_path_factory.mktemp("tree") / "swat")


def audit(tree, *names, **options):
    return switch_audit(*tree, names, record="ctl", **options)


def detail(tree, name, **options):
    return switch_detail(*tree, name, record="ctl", **options)


def branch(found, at):
    return next(row for row in found["branches"] if row["at"] == at)


# --------------------------------------------------------------- conditions

def values(text: str, path: str = "cc%pet"):
    condition = read_condition(text, path)
    cells = _cells_of([condition])
    return tuple(describe(cell for cell in cells if condition.holds(_one(cell)) in wanted)["text"]
                 for wanted in ((True,), (True, None)))


@pytest.mark.parametrize("text, enters, possible", [
    ("cc%pet == 1", "1", "1"),
    ("1 .EQ. cc%PET", "1", "1"),
    ("cc%pet /= 1", "any value except 1", "any value except 1"),
    ("cc%pet > 0", "1 or more", "1 or more"),  # a threshold, never "code 0" or "code 1"
    ("0 < cc%pet", "1 or more", "1 or more"),
    (".not. cc%pet == 1", "any value except 1", "any value except 1"),
    (".not. (.not. (cc%pet >= 2))", "2 or more", "2 or more"),
    ("cc%pet >= 1 .and. cc%pet <= 3", "1 to 3", "1 to 3"),
    ("cc%pet < 1 .or. cc%pet == 4", "0 or less or 4", "0 or less or 4"),
    ("x > 0. .and. cc%pet == 1", "no value", "1"),
    ("x > 0. .or. cc%pet == 1", "1", "any value"),
    # .and. binds tighter than .or.
    ("x > 0. .and. cc%pet == 1 .or. cc%pet == 2", "2", "1 or 2"),
    (".not. (x > 0. .and. cc%pet == 1)", "any value except 1", "any value"),
    ("(cc%pet == 1) .eqv. .true.", "no value", "any value"),
    ("cc%pet == 1 .neqv. cc%pet == 2", "1 or 2", "1 or 2"),
    ("cc%pet == n", "no value", "any value"),
    ("cc%pet + 1 == 2", "no value", "any value"),
    ("cc%petfile == 1", "no value", "any value"),
])
def test_which_values_enter_and_which_are_only_possible(text, enters, possible):
    assert values(text) == (enters, possible)


def test_a_longer_name_is_not_the_switch():
    assert mentions("a(i) % pet == 1", "a%pet")
    assert not mentions("a%petfile == 1", "a%pet") and not mentions("b%a%pet == 1", "a%pet")


# ---------------------------------------------------------------- inventory

@requires_corpus
def test_every_field_is_counted_once_and_not_every_integer_is_a_switch(tree):
    found = audit(tree)
    assert found["totals"]["fields"] == 12 == sum(found["counts"][name]["total"] for name in (
        "switches", "unclassified", "excluded"))
    assert found["totals"]["integers"] == 9
    assert {row["variable"]: row["evidence"] for row in found["switches"]} == {
        "ctl%mode": "documented_and_tested", "ctl%modes": "documented_and_tested",
        "ctl%bare": "documented_and_tested", "ctl%silent": "tested_only", "ctl%lied": "tested_only"}
    assert {row["variable"]: row["reason"] for row in found["unclassified"]} == {
        "ctl%limit": "only_ordering_tests", "ctl%idle": "no_direct_use_found", "ctl%days": "no_direct_use_found"}
    assert {row["variable"]: row["reason"] for row in found["excluded"]} == {
        "ctl%name": "not_integer", "ctl%list": "array", "ctl%rate": "not_integer", "ctl%sub": "record"}
    days = next(row for row in found["unclassified"] if row["variable"] == "ctl%days")
    assert days["unknowns"] == {"comment": 1, "documentation": 1}


@requires_corpus
def test_options_on_one_line_or_across_two_are_read_and_cited(tree):
    rows = {row["variable"]: row for row in audit(tree)["switches"]}
    assert [(code["value"], code["meaning"], code["at"]) for code in rows["ctl%modes"]["documented"]] == [
        (0, ["curve"], ["ctl_module.f90:10"]), (1, ["green (reserved, not ready)"], ["ctl_module.f90:10"]),
        (2, ["third"], ["ctl_module.f90:11"])]
    assert [code["value"] for code in rows["ctl%bare"]["documented"]] == [0, 1]
    # The single-switch command keeps its own, narrower reading.
    assert [row["value"] for row in switch_report(*tree, "ctl%modes")["documented"]] == [0]


@requires_corpus
def test_a_threshold_is_not_a_code_and_missing_comments_are_not_differences(tree):
    rows = {row["variable"]: row for row in audit(tree)["switches"]}
    mode = rows["ctl%mode"]
    assert {(row["relation"], row["value"], row.get("negated", False)) for row in mode["tests"]} == {
        ("==", 1, False), ("==", 2, True), (">", 0, False)}
    # 0 is only a threshold, so no test names it; 2 is tested and not documented; 77 is another variable's.
    assert {(row["difference"], row.get("value")) for row in mode["differences"]} == {
        ("documented_not_named_in_a_test", 0), ("tested_not_documented", 2)}
    assert rows["ctl%silent"]["differences"] == [] and rows["ctl%silent"]["unknowns"] == {"documentation": 1}
    assert [(row["difference"], row["at"]) for row in rows["ctl%lied"]["differences"]] == [
        ("said_unused_but_read", ["ctl_module.f90:17", "work.f90:22"])]


NO_PICK = "      subroutine pick\n      end subroutine pick\n"


def routine(*lines: str) -> str:
    return "\n".join(["      subroutine work (x)", "        use ctl_module", "        implicit none",
                      "        real, intent (inout) :: x", "        integer, parameter :: on = 1",
                      *(f"        {line}" for line in lines), "      end subroutine work", ""])


def differences(found, name):
    return [row for row in found["differences"] if row["difference"] == name]


@requires_corpus
@pytest.mark.parametrize("case", ["on", "on:5", "7, on"])
def test_a_case_that_is_not_a_number_leaves_missing_values_uncertain(tmp_path, case):
    work = routine("select case (ctl%mode)", "case (0)", "  x = 0.", f"case ({case})", "  x = 1.", "end select",
                   # Beside it, a select whose cases are all numbers still says what it leaves out.
                   "select case (ctl%mode)", "case (0)", "  x = 2.", "end select")
    built = build(tmp_path / "a", work=work, pick=NO_PICK)
    found = detail(built, "mode")
    unsure, sure = differences(found, "select_without_default")
    beyond = [7] if "7" in case else []
    assert (unsure["at"], unsure["coverage"], unsure["known_values_without_a_case"]) == (["work.f90:6"], "uncertain", None)
    assert unsure["values_no_literal_case_selects"] == [1]
    assert unsure["unresolved_cases"] == [{"at": "work.f90:9", "part": case.rpartition(", ")[2]}]
    assert "coverage" not in sure and sure["known_values_without_a_case"] == [1, *beyond]
    unnamed, = differences(found, "documented_not_named_in_a_test")
    assert (unnamed["value"], unnamed["coverage"], unnamed["unresolved_at"]) == (1, "uncertain", ["work.f90:9"])
    text = as_text(audit(built, "mode"))
    first, second = (line for line in text.splitlines() if "select_without_default" in line)
    assert "no case for" not in first and "uncertain" in first and "no case for 1" in second


@requires_corpus
@pytest.mark.parametrize("default", [False, True])
def test_numbered_cases_alone_are_not_uncertain(tmp_path, default):
    work = routine("select case (ctl%mode)", "case (0)", "  x = 0.", *["case default", "  x = 1."] * default, "end select")
    found = audit(build(tmp_path / "a", work=work, pick=NO_PICK), "mode")["switches"][0]
    assert [row["known_values_without_a_case"] for row in differences(found, "select_without_default")] == (
        [] if default else [[1]])
    assert not any("coverage" in row for row in found["differences"])


@requires_corpus
@pytest.mark.parametrize("line, at", [
    ("if (ctl%mode == on) x = 1.", ["work.f90:7"]), ("do while (ctl%mode == on)", ["work.f90:7"]),
    ("if (x == on) x = 1.", None)])  # The constant is there, but not compared with the switch.
def test_a_constant_in_a_test_may_name_a_documented_code(tmp_path, line, at):
    work = routine("if (ctl%mode == 0) x = 0.", line, *["  x = 2.", "end do"] * line.startswith("do"))
    row, = differences(detail(build(tmp_path / "a", work=work, pick=NO_PICK), "mode"), "documented_not_named_in_a_test")
    assert (row["value"], row.get("unresolved_at")) == (1, at) and (row.get("coverage") == "uncertain") == bool(at)


@requires_corpus
def test_a_loop_condition_keeps_its_negation(tmp_path):
    loops = ("do while (ctl%mode == 3)", "do while (.not. (ctl%mode == 3))", "do while (.not. (.not. ctl%mode == 4))",
             "do while (x > 0. .and. .not. (ctl%mode > 0))", "wait: do while (.not. ctl%mode == 5)")
    work = routine(*(line for loop in loops for line in (
        loop, "  x = 1.", "end do wait" if loop.startswith("wait") else "end do")))
    built = build(tmp_path / "a", work=work, pick=NO_PICK)
    row = audit(built, "mode")["switches"][0]
    assert {(test["at"][0], test["relation"], test["value"], test.get("negated", False)) for test in row["tests"]} == {
        ("work.f90:6", "==", 3, False), ("work.f90:9", "==", 3, True), ("work.f90:12", "==", 4, False),
        ("work.f90:15", ">", 0, True), ("work.f90:18", "==", 5, True)}
    text = as_text(audit(built, "mode"))
    assert "do while: == 3  x1  (work.f90:6)" in text and "do while: not == 3  x1  (work.f90:9)" in text
    # Still no branches, and `.not. > 0` takes in 0 but not 1.
    found = detail(built, "mode")
    assert found["branches"] == [] and [gap["gap"] for gap in found["unknowns"]] == ["unsupported_construct"] * 5
    assert {row["value"]: row.get("in_range_at") for row in differences(found, "documented_not_named_in_a_test")} == {
        0: ["work.f90:15"], 1: None}


@requires_corpus
def test_a_subset_keeps_source_order_and_a_wrong_name_is_refused(tree):
    found = audit(tree, "modes", "CTL%mode")
    assert [row["variable"] for row in found["switches"]] == ["ctl%mode", "ctl%modes"]
    assert (found["totals"]["fields"], found["totals"]["selected"]) == (12, 2)
    for wrong in ("absent", "other%mode"):
        with pytest.raises(ValueError):
            audit(tree, wrong)


@requires_corpus
def test_pages_join_up_and_name_the_next_command(tree):
    whole = audit(tree)["switches"]
    first = audit(tree, section="switches", limit=2)
    assert first["counts"]["switches"] == {"total": 5, "shown": 2, "omitted": 3, "next_offset": 2}
    assert first["next"] == ["swatplus-verify audit --record ctl --section switches --offset 2 --limit 2"]
    assert "excluded" not in first and first["counts"]["excluded"]["total"] == 4
    rest = audit(tree, section="switches", offset=2, limit=50)
    assert first["switches"] + rest["switches"] == whole and rest["next"] == []
    for wrong in ({"section": "guarded"}, {"offset": 1}, {"limit": 0}, {"limit": 501}):
        with pytest.raises(ValueError):
            audit(tree, **wrong)


# ----------------------------------------------------------------- branches

@requires_corpus
def test_an_if_chain_carries_the_tests_before_each_branch(tree):
    found = detail(tree, "mode")
    first, second, last = (branch(found, f"work.f90:{line}") for line in (7, 14, 16))
    assert (first["enters_when"]["text"], first["possible_when"]["text"]) == ("no value", "1")
    assert first["also_depends_on"] == ["x > 0."] and first["documented_as"] == {"value": 1, "meaning": ["second"]}
    # Not 2, and the first test false, which 1 does not guarantee.
    assert (second["enters_when"]["text"], second["possible_when"]["text"]) == ("any value except 1 or 2",
                                                                                "any value except 2")
    assert (last["enters_when"]["text"], last["possible_when"]["text"]) == ("2", "2")
    assert "also_depends_on" not in last and len(last["earlier_tests_false"]) == 2
    assert {row["construct_at"] for row in (first, second, last)} == {"work.f90:7"}
    threshold = branch(found, "work.f90:19")
    assert threshold["enters_when"] == {"text": "1 or more", "ranges": [[1, None]]}
    assert "documented_as" not in threshold and "guards" not in threshold


@requires_corpus
def test_guarded_statements_keep_repeats_nesting_and_continuations(tree):
    found = detail(tree, "mode", at="work.f90:7")
    rows = [row for row in found["guarded"] if row["branch"] == "work.f90:7"]
    assert [(row["kind"], row["name"], row["at"]) for row in rows] == [
        ("call", "step", "work.f90:8"), ("call", "step", "work.f90:10"), ("assignment", "x", "work.f90:12")]
    assert rows[0]["within"] == [] and rows[0]["defined_at"] == "step.f90:1"
    assert [(row["kind"], row["at"]) for row in rows[1]["within"]] == [
        ("do", "work.f90:9"), ("logical if", "work.f90:10")]
    assert rows[1]["statement"] == "call step"
    assert rows[2]["source_lines"] == ["          x = x +   &", "              1."]
    assert {row["construct_at"] for row in found["branches"]} == {"work.f90:7"} and len(found["tests"]) == 2
    only = detail(tree, "mode", at="work.f90:14")
    assert [row["at"] for row in only["branches"]] == ["work.f90:14"]
    assert [row["at"] for row in only["guarded"]] == ["work.f90:15"]
    with pytest.raises(ValueError):
        detail(tree, "mode", at="work.f90:8")


@requires_corpus
def test_an_early_return_and_a_nested_test_of_the_same_switch_are_flagged(tree):
    left = detail(tree, "lied")["branches"][0]
    assert left["enters_when"]["text"] == "any value except 0" and left["can_skip_what_follows"] == ["work.f90:22"]
    inner = branch(detail(tree, "bare"), "work.f90:25")
    assert inner["enclosed_by_tests_of_the_switch"] == ["work.f90:24"]


@requires_corpus
def test_a_select_with_ranges_an_empty_case_and_a_value_that_is_not_a_number(tree):
    found = detail(tree, "modes")
    shown = {row["at"]: (row["enters_when"]["text"], row["possible_when"]["text"]) for row in found["branches"]}
    assert shown == {"pick.f90:7": ("0", "0"), "pick.f90:8": ("1 or 2 or 7", "1 or 2 or 7"),
                     "pick.f90:11": ("no value", "any value"),
                     "pick.f90:13": ("no value", "any value except 0 to 2 or 7")}
    assert branch(found, "pick.f90:7")["guards_statements"] == {}
    assert branch(found, "pick.f90:8")["can_skip_what_follows"] == ["pick.f90:10"]
    assert [(row["gap"], row["part"]) for row in found["unknowns"]] == [("unread_test", "own")]
    assert [row["at"] for row in found["assigned"]] == ["pick.f90:16"]
    assert all(row["local_path"] == "chosen%modes" for row in (*found["tests"], *found["assigned"]))


UNSUPPORTED = """\
      subroutine odd (x, a)
        use ctl_module
        implicit none
        real, intent (inout) :: x, a(3)
        do while (ctl%mode == 1)
          x = 1.
        end do
        select case (ctl%mode + 1)
        case (1)
          x = 2.
        end select
        if (ctl%mode == 1) then; x = 3.
        end if
        if (ctl%mode == 1) then
        else
          x = 4.
        end if
        if (ctl%mode == 1) then
          where (a > 0.)
            a = 0.
          end where
          do; x = 5.; exit; end do
        end if
      end subroutine odd
"""


@requires_corpus
def test_what_is_not_supported_is_a_gap_and_never_a_branch(tmp_path):
    found = detail(build(tmp_path / "a", odd=UNSUPPORTED), "mode", limit=100)
    rows = {row["at"] for row in found["branches"]}
    gaps = {(row["gap"], row["at"]) for row in found["unknowns"]}
    assert {("unsupported_construct", "odd.f90:5"), ("unsupported_construct", "odd.f90:8"),
            ("unknown_branches", "odd.f90:12")} <= gaps
    assert not {f"odd.f90:{line}" for line in (5, 8, 9, 12)} & rows
    empty, other = branch(found, "odd.f90:14"), branch(found, "odd.f90:15")
    assert empty["guards_statements"] == {} and empty["enters_when"]["text"] == "1"
    assert other["enters_when"]["text"] == "any value except 1"
    inside = [row for row in found["guarded"] if row["branch"] == "odd.f90:18"]
    assert next(row for row in inside if row["name"] == "a")["within_is"].startswith("partial")
    assert all(row["within_is"].startswith("ambiguous") for row in inside if row["at"] == "odd.f90:22")


@requires_corpus
def test_a_preprocessor_line_leaves_the_branches_unknown(tmp_path):
    text = WORK.replace("        integer :: k\n", "        integer :: k\n#ifdef X\n        k = 0\n#endif\n")
    found = detail(build(tmp_path / "a", work=text), "mode")
    assert found["branches"] == [] and found["tests"]
    assert {row["gap"] for row in found["unknowns"]} == {"unknown_branches"}


# ------------------------------------------------------------ refusing to say

@requires_corpus
def test_two_records_of_one_name_need_a_module(tmp_path):
    spare = MODULE.replace("ctl_module", "spare_module").replace("controls", "others").replace("inner", "core")
    both = build(tmp_path / "a", spare=spare)
    for found in (audit(both), detail(both, "mode")):
        assert (found["status"], found["reason"]) == ("uncertain", "ambiguous_declaration")
        assert as_text(found).startswith("uncertain: ")
    mine = audit(both, module="ctl_module")
    assert mine["module"] == "ctl_module" and mine["counts"]["switches"]["total"] == 5
    assert "--module ctl_module" in mine["switches"][0]["next"]
    theirs = audit(both, module="spare_module")
    assert theirs["totals"]["switches:documented_only"] == 3 and "switches:tested_only" not in theirs["totals"]


@requires_corpus
def test_changed_source_or_a_wrong_target_gives_no_answer(tmp_path):
    index, folder = build(tmp_path / "a")
    for name in ("list", "name"):
        with pytest.raises(ValueError):
            detail((index, folder), name)
    assert audit((index, None))["reason"] == "source_not_supplied"
    path = folder / "src" / "work.f90"
    path.write_text(path.read_text(encoding="utf-8") + "! later\n", encoding="utf-8")
    for found in (audit((index, folder)), detail((index, folder), "mode")):
        assert (found["status"], found["reason"]) == ("uncertain", "stale_facts")
        assert "switches" not in found and "branches" not in found


# ---------------------------------------------------------------- the command

@requires_corpus
def test_the_command_in_both_formats(tmp_path, capsys):
    index, folder = build(tmp_path / "with space")
    facts = tmp_path / "swatplus-facts.json"
    save_snapshot(index, facts)
    save_rhs(index, facts.with_name("swatplus-rhs.json"))
    common = ["--source", str(folder), "--facts", str(facts), "--record", "ctl"]
    assert main(["audit", "mode", *common]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["switches"][0]["variable"] == "ctl%mode"
    assert f'--source "{folder.as_posix()}"' in answer["switches"][0]["next"]
    assert main(["audit", "mode", "--detail", "--section", "branches", "--format", "text", *common]) == 0
    text = capsys.readouterr().out
    assert "enters when no value on its own; possible when 1" in text and "guarded 0/" in text
    assert main(["audit", *common, "--format", "text", "--guidance"]) == 0
    assert "Say how many you left out" in capsys.readouterr().out
    for wrong in (["--detail"], ["mode", "bare", "--detail"], ["mode", "--at", "work.f90:7"],
                  ["mode", "--section", "guarded"]):
        with pytest.raises(SystemExit) as stop:
            main(["audit", *wrong, *common])
        assert stop.value.code == 2
        capsys.readouterr()


# ------------------------------------------------------------ pinned SWAT+ dev

@requires_dev
def test_the_audit_on_swatplus_dev():
    index = _load(Path(DEV_FACTS))
    source = PinnedSource.open(index, DEV)
    found = switch_audit(index, source, limit=50)
    assert (found["totals"]["fields"], found["totals"]["integers"]) == (26, 23)
    assert [found["counts"][name]["total"] for name in ("switches", "unclassified", "excluded")] == [17, 6, 3]
    rows = {row["variable"].partition("%")[2]: row for row in found["switches"]}
    named = {name: {(item["difference"], item.get("value")) for item in row["differences"]} for name, row in rows.items()}
    assert ("tested_not_documented", 3) in named["pet"]
    assert named["gampt"] == set() and [code["value"] for code in rows["gampt"]["documented"]] == [0, 1]
    assert named["nostress"] == {("documented_not_named_in_a_test", 0)}
    assert named["crk"] == {("default_not_documented", 0)}
    assert ("documented_not_named_in_a_test", 1) in named["cswat"]
    assert named["nam1"] == {("said_unused_but_read", None)}
    assert sum(test["sites"] for test in rows["cswat"]["tests"]) == 51

    gampt = switch_detail(index, source, "gampt", limit=50)
    assert branch(gampt, "ero_ovrsed.f90:133")["enters_when"]["text"] == "1 or more"
    assert [(branch(gampt, at)["enters_when"]["text"], branch(gampt, at)["calls"]) for at in (
        "sq_volq.f90:23", "sq_volq.f90:25")] == [("0", ["sq_daycn"]), ("any value except 0", ["sq_greenampt"])]
    crack = branch(switch_detail(index, source, "crk"), "surface.f90:53")
    assert (crack["enters_when"]["text"], crack["possible_when"]["text"]) == ("no value", "1")
    assert crack["also_depends_on"] == ["surfq(j) > 0."] and crack["guards"] == ["if (precip_eff > 0.1) (line 49)"]
    carbon = switch_detail(index, source, "cswat", at="hru_control.f90:396")
    assert carbon["branches"][0]["calls"] == ["mgt_biomix", "cbn_surfrsd_decomp", "cbn_rsd_transfer", "cbn_zhang2"]
    assert branch(switch_detail(index, source, "cswat", limit=100), "carbon_bsn_read.f90:47")["can_skip_what_follows"]
    stress = switch_detail(index, source, "nostress", section="guarded")
    assert [row["at"].rpartition(":")[2] for row in stress["guarded"]] == [
        "108", "109", "110", "111", "112", "113", "118", "119"]
    heat = branch(switch_detail(index, source, "gwflow", at="ch_temp.f90:339"), "ch_temp.f90:352")
    assert heat["enters_when"]["text"] == "any value except 1" and "also_depends_on" not in heat
