"""The four verification pilots: what they may say, and what they must not.

Most tests build a small source tree and change one thing in it. They need the
parser. The first group needs nothing, and the last reads the pinned release.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tamandua.index import build_source_index, save_rhs, save_snapshot
from tamandua.index.build import source_fingerprint
from tamandua.index.claims import _identity, check_call, recheck_call, references
from tamandua.index.follow import change, follow_call, terms
from tamandua.index.pinned import PinnedSource, Unverifiable, paged
from tamandua.index.reads import Scope
from tamandua.index.switches import _case, _tests, switch_report
from tamandua.index.verify_cli import main
from tamandua.mcp.server import load_bundled_snapshot

CORPUS = os.environ.get("SWATPLUS_REFERENCE_CORPUS")
SOURCE = os.environ.get("SWATPLUS_SOURCE")


def _corpus_available() -> bool:
    try:
        import swatplus_reference  # noqa: F401
    except ImportError:
        return bool(CORPUS and (Path(CORPUS) / "src").is_dir())
    return True


requires_corpus = pytest.mark.skipif(
    not _corpus_available(), reason="no swatplus-reference-corpus (set SWATPLUS_REFERENCE_CORPUS)")
requires_release = pytest.mark.skipif(not SOURCE or not Path(SOURCE).is_dir(),
                                      reason="no SWAT+ source checkout (set SWATPLUS_SOURCE)")

MODULE = """\
      module pool_module
        type switches
          integer :: pet = 0     !! method code
                                 !!   0 = first
                                 !!   1 = second
                                 !!   5 = never tested
          integer :: other = 0   !! not used
        end type switches
        type (switches) :: cc
        type soil
          real :: no3 = 0.
          real :: nh4 = 0.
        end type soil
        type (soil), dimension(:), allocatable :: sol
        type budget
          real :: denit = 0.
          real :: fert = 0.
        end type budget
        type (budget), dimension(:), allocatable :: bud
      end module pool_module
"""
TOP = """\
      subroutine top (j)
        use pool_module
        implicit none
        integer, intent (in) :: j
        real :: amount
        amount = 1.
        if (j > 0) then
          call apply (j, amount)
        end if
        call other_work
        call apply (j, &
          kg = 2. * amount)
        ! call apply (j, 9.)
      end subroutine top
"""
APPLY = """\
      subroutine apply (jj, kg)
        use pool_module
        implicit none
        integer, intent (in) :: jj
        real, intent (in) :: kg
        real :: wdn
        sol(jj)%no3 = sol(jj)%no3 + kg
        bud(jj)%fert = bud(jj)%fert + kg
        wdn = 0.1 * sol(jj)%no3
        if (cc%pet /= 1) then
          sol(jj)%no3 = max (1.e-6, sol(jj)%no3 - wdn)
        end if
        bud(jj)%denit = bud(jj)%denit + wdn
        sol(jj)%nh4 = sol(jj)%nh4 * 0.5
        if (kg > 3.) call other_work
      end subroutine apply
"""
OTHER = """\
      subroutine other_work
        use pool_module
        implicit none
        select case (cc%pet)
        case (0)
        case (1, 7)
          sol(1)%nh4 = 0.
        end select
      end subroutine other_work
"""
TREE = {"pool_module.f90": MODULE, "top.f90": TOP, "apply.f90": APPLY, "other_work.f90": OTHER}


def build(folder: Path, **changed: str | None):
    """A tree with some files replaced (``None`` leaves one out), and its facts."""
    (folder / "src").mkdir(parents=True)
    files = {**TREE, **{f"{name}.f90": text for name, text in changed.items()}}
    for name, text in files.items():
        if text is not None:
            (folder / "src" / name).write_text(text, encoding="utf-8", newline="\n")
    return build_source_index(folder, Path(CORPUS) if CORPUS else None), folder


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus")
    return build(tmp_path_factory.mktemp("tree") / "swat")


@pytest.fixture(scope="module")
def cited(tree):
    """Citations of the two calls ``top`` makes to ``apply``."""
    return [check_call(*tree, "top", "apply", f"top.f90:{line}")["citation"] for line in (8, 11)]


def reseal(citation: dict) -> dict:
    """An edited citation given a fingerprint that fits it."""
    body = {key: value for key, value in citation.items() if key != "citation_id"}
    return {**body, "citation_id": _identity(body)}


# ---------------------------------------------------------- without a parser

@pytest.mark.parametrize("text, found", [
    ("call foo (a, b)", ["call"]), ("if (x > 0) call FOO", ["call"]), ("10 call foo(1)", ["call"]),
    ("y = foo(a) + foo(b)", ["function", "function"]), ("if (foo(a) > 1.) x = 2", ["function"]),
    ("call foobar (a)", []), ("call a%foo (b)", []), ("y = a%foo(b)", []), ("print *, 'call foo (a)'", []),
    ("external :: foo", []), ("real :: foo(3)", []), ("external foo", []), ("end subroutine foo", []),
])
def test_only_a_call_in_code_counts(text, found):
    assert [item.form for item in references(text, "foo")] == found


NAMES = Scope(frozenset({"x", "w", "a", "b", "k"}))


def test_a_sum_is_split_only_where_it_adds():
    assert [(item.sign, item.text) for item in terms("x - 1.e-6 * w + max(a - b, 2.)**(-1) / k", NAMES)] == [
        ("+", "x"), ("-", "1.e-6 * w"), ("+", "max(a - b, 2.)**(-1) / k")]
    assert [item.sign for item in terms("-a + b", NAMES)] == ["-", "+"]


@pytest.mark.parametrize("target, expression, operation, shared", [
    ("x", "x + w", "accumulates", ["w"]), ("x", "w + x", "accumulates", ["w"]),
    ("x", "Max(1.e-6, x - w)", "accumulates", ["w"]), ("x", "x * w", "unresolved", None),
    ("x", "w - x", "unresolved", None), ("x", "max(x, w)", "unresolved", None), ("x", "w", "sets", None),
    ("a(1)", "a(2) + w", "unresolved", None), ("x", "x + x * w", "unresolved", None)])
def test_only_a_plain_running_sum_accumulates(target, expression, operation, shared):
    found = change(target, expression, NAMES)
    assert found.operation == operation
    assert shared is None or [item.text for item in found.terms] == shared


def test_tests_that_are_not_plain_integers_are_left_unread():
    assert _tests("(cc%pet == 3 .and. j > 0) .or. 2 < cc%pet", "cc%pet") == (
        [{"relation": "==", "value": 3}, {"relation": ">", "value": 2}], [])
    assert _tests("cc%pet == limit", "cc%pet") == ([], ["cc%pet == limit"])
    assert _tests("cc%petfile == 'x'", "cc%pet")[0] == []
    assert _case("case (1, 3:5, n)") == ([{"relation": "==", "value": 1}, {"relation": "range", "from": 3, "to": 5}],
                                         ["n"])


def test_paging_counts_what_it_leaves_out():
    rows = {"a": [{"n": n} for n in range(5)], "b": [{}]}
    page = paged(rows, "a", 2, 2)
    assert page["a"] == [{"n": 2}, {"n": 3}] and "b" not in page
    assert page["counts"] == {"a": {"total": 5, "shown": 2, "omitted": 3, "next_offset": 4},
                              "b": {"total": 1, "shown": 0, "omitted": 1}}
    for bad in (("c", 0, 2), ("", 1, 2), ("a", -1, 2), ("a", 0, 0)):
        with pytest.raises(ValueError):
            paged(rows, *bad)


def test_without_matching_source_nothing_is_claimed(tmp_path):
    index = load_bundled_snapshot()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "hru_control.f90").write_text("      subroutine hru_control\n      end subroutine\n")
    for source, reason in ((None, "source_not_supplied"), (tmp_path, "stale_facts"), (tmp_path / "no", "source_unusable")):
        for found in (check_call(index, source, "hru_control", "et_pot", "hru_control.f90:297"),
                      switch_report(index, source), follow_call(index, source, "pl_fert", dummy="frt_kg")):
            assert (found["status"], found["reason"]) == ("uncertain", reason) and "evidence" not in found
            assert "source_lines" not in json.dumps(found)


@pytest.mark.parametrize("arguments", [
    ("a b", "c", "x.f90:1"), ("a", "c;", "x.f90:1"), ("a", "c", "x.f90"), ("a", "c", "x.f90:0x1"), ("a", "c", None)])
def test_a_malformed_claim_is_refused(arguments):
    with pytest.raises(ValueError):
        check_call(load_bundled_snapshot(), None, *arguments)


# ----------------------------------------------------------------- the claim

def test_a_supported_claim_shows_the_exact_lines(tree):
    found = check_call(*tree, "TOP", "Apply", "src/top.f90:12")
    assert found["status"] == "supported" and found["evidence"]["at"] == "top.f90:11"
    assert found["evidence"]["source_lines"] == ["        call apply (j, &", "          kg = 2. * amount)"]
    assert found["citation"]["pin"]["source_fingerprint"] == source_fingerprint(tree[1] / "src")
    assert [row["at"] for row in found["other_calls"]["sites"]] == ["top.f90:8"]


@pytest.mark.parametrize("caller, callee, at, status, reason", [
    ("top", "apply", "top.f90:10", "contradicted", "not_this_call"),
    ("top", "apply", "top.f90:13", "contradicted", "no_statement"),
    ("top", "apply", "top.f90:99", "contradicted", "outside_procedure"),
    ("top", "apply", "apply.f90:8", "contradicted", "other_file"),
    ("top", "apply", "../../secret.f90:8", "contradicted", "other_file"),
    ("nowhere", "apply", "top.f90:8", "uncertain", "unknown_procedure"),
    ("top", "nothing", "top.f90:8", "uncertain", "callee_not_indexed")])
def test_a_claim_that_is_not_supported_says_why(tree, caller, callee, at, status, reason):
    found = check_call(*tree, caller, callee, at)
    assert (found["status"], found["reason"]) == (status, reason) and "citation" not in found


@requires_corpus
def test_two_procedures_of_one_name_leave_the_claim_open(tmp_path):
    twice = build(tmp_path / "a", spare=APPLY.replace("0.1", "0.2"))
    found = check_call(*twice, "top", "apply", "top.f90:8")
    assert (found["status"], found["reason"], len(found["defined_at"])) == ("uncertain", "ambiguous_procedure", 2)


@requires_corpus
def test_an_interface_body_is_not_a_second_definition(tmp_path):
    header = "      module faces\n        interface\n          subroutine apply (jj, kg)\n            integer :: jj\n" \
             "            real :: kg\n          end subroutine apply\n        end interface\n      end module faces\n"
    assert PinnedSource.open(*build(tmp_path / "a", faces=header)).definitions("apply") == ["apply.f90:1"]


def test_a_routine_is_found_whatever_stands_around_its_header():
    """Only files that can define a name are read for it, so none may be passed over."""
    texts = {"a.f90": "! the end of the program\nsubroutine one\nend subroutine one\n",
             "b.f90": "recursive SUBROUTINE &\n  ! why\n  & Two(x)\nend subroutine\nmodule &\n three\nend module\n",
             "c.f90": "! subroutine one is elsewhere\ncall one\n! module\nmodule four\nend module four\n"}
    pinned = PinnedSource(None, texts)
    assert pinned.definitions("one") == ["a.f90:2"] and pinned.definitions("TWO") == ["b.f90:1"]
    assert pinned.definitions("three") == [] == pinned.definitions("elsewhere")
    assert [len(pinned.names.modules(name)) for name in ("three", "four", "one")] == [1, 1, 0]


@requires_corpus
def test_a_call_behind_the_preprocessor_is_uncertain(tmp_path):
    text = TOP.replace("        call other_work\n", "#ifdef FAST\n        call other_work\n#endif\n")
    found = check_call(*build(tmp_path / "a", top=text), "top", "other_work", "top.f90:11")
    assert (found["status"], found["reason"]) == ("uncertain", "conditional_compilation")


@requires_corpus
def test_source_edited_after_the_facts_were_built_is_refused(tmp_path):
    index, folder = build(tmp_path / "a")
    opened = PinnedSource.open(index, folder)
    (folder / "src" / "top.f90").write_text(TOP.replace("call apply", "call apple"), encoding="utf-8")
    assert check_call(index, folder, "top", "apply", "top.f90:8")["reason"] == "stale_facts"
    assert check_call(index, opened, "top", "apply", "top.f90:8")["status"] == "supported"  # the bytes it proved


@requires_corpus
def test_a_source_file_linked_from_outside_is_refused(tmp_path):
    index, folder = build(tmp_path / "a")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "extra.f90").write_text(TOP, encoding="utf-8")
    try:
        (folder / "src" / "extra.f90").symlink_to(outside / "extra.f90")
    except OSError:
        # Windows without the link privilege: a junction needs none.
        _winapi = pytest.importorskip("_winapi")
        _winapi.CreateJunction(str(outside), str(folder / "src" / "linked"))
    with pytest.raises(Unverifiable) as problem:
        PinnedSource.open(index, folder)
    assert problem.value.reason == "source_outside_root"


@requires_corpus
def test_a_call_only_the_parser_sees_settles_nothing(cited, tmp_path):
    """The parser takes this printed text for a call. The statement says it is not one."""
    text = TOP.replace("        ! call apply (j, 9.)", '        write (*,*) "call apply (j, 9.)"')
    first = build(tmp_path / "a", top=text)
    found = check_call(*first, "top", "apply", "top.f90:13")
    assert (found["status"], found["reason"]) == ("uncertain", "parser_and_text_disagree")
    assert recheck_call(cited[0], *first)["status"] == "unchanged"  # found whole, so the other line cannot matter
    lost = again(cited[0], tmp_path / "b", top=text.replace("          call apply (j, amount)\n", ""))
    assert (lost["status"], lost["reason"]) == ("uncertain", "parser_and_text_disagree")


# --------------------------------------------------------------- the recheck

def again(citation, tmp_path, **changed):
    return recheck_call(citation, *build(tmp_path / "new", **changed))


@requires_corpus
@pytest.mark.parametrize("edit, status, now, exact", [
    (lambda text: text, "unchanged", "top.f90:8", True),
    (lambda text: "! note\n\n" + text, "moved", "top.f90:10", True),
    (lambda text: text.replace("          call apply (j, amount)", "          CALL apply(j,amount) ! now"),
     "unchanged", "top.f90:8", False),
    (lambda text: text.replace("call apply (j, amount)", "call apply (j, amount * 3.)"), "changed", "top.f90:8", False)])
def test_a_citation_is_found_again(cited, tmp_path, edit, status, now, exact):
    found = again(cited[0], tmp_path, top=edit(TOP))
    assert (found["status"], found["evidence"]["at"], found["exact_lines_same"]) == (status, now, exact)
    assert found["claim_still_holds"] is True and found["surroundings"] == "same"
    assert found["citation"]["pin"]["source_fingerprint"] == found["pin"]["source_fingerprint"]


@requires_corpus
def test_a_new_condition_around_the_same_call_is_reported(cited, tmp_path):
    found = again(cited[0], tmp_path, top=TOP.replace("j > 0", "j > 1"))
    assert (found["status"], found["surroundings"]) == ("unchanged", "changed")


@requires_corpus
def test_a_removed_call_is_missing_though_another_remains(cited, tmp_path):
    found = again(cited[0], tmp_path, top=TOP.replace("          call apply (j, amount)\n", ""))
    assert (found["status"], found["reason"], found["claim_still_holds"]) == ("missing", "call_removed", False)
    assert found["remaining_calls"]["total"] == 1


@requires_corpus
def test_two_edited_calls_are_not_paired_by_guess(cited, tmp_path):
    text = TOP.replace("(j, amount)", "(j, 4.)").replace("2. * amount", "5.")
    found = again(cited[0], tmp_path, top=text)
    assert (found["status"], found["claim_still_holds"], len(found["candidates"])) == ("uncertain", None, 2)


@requires_corpus
def test_a_repeated_call_is_matched_by_its_surroundings_or_not_at_all(tmp_path):
    twice = TOP.replace("        call other_work\n", "        call other_work\n        call other_work\n        amount = 2.\n")
    first = build(tmp_path / "a", top=twice)
    citation = check_call(*first, "top", "other_work", "top.f90:11")["citation"]
    assert citation["anchor"]["identical_statements"] == 2
    assert again(citation, tmp_path / "b", top="! moved\n" + twice)["evidence"]["at"] == "top.f90:12"
    kept = again(citation, tmp_path / "c", top=twice.replace("amount = 1.", "amount = 3."))
    assert (kept["status"], kept["reason"]) == ("unchanged", "same_surroundings")
    lost = again(citation, tmp_path / "d", top=twice.replace("        amount = 2.\n", "        amount = 9.\n"))
    assert (lost["status"], lost["reason"], len(lost["candidates"])) == ("uncertain", "repeated_statement", 2)
    one = again(citation, tmp_path / "e", top=TOP)
    assert (one["status"], one["reason"]) == ("uncertain", "repeated_statement")


@requires_corpus
def test_a_renamed_or_deleted_scope(cited, tmp_path):
    renamed = again(cited[0], tmp_path / "a", top=TOP.replace("subroutine top", "subroutine upper"))
    assert (renamed["status"], renamed["reason"]) == ("uncertain", "caller_missing")
    assert renamed["candidates"][0]["at"] == "top.f90:8"
    gone = again(cited[0], tmp_path / "b", top=None)
    assert (gone["status"], gone["reason"]) == ("missing", "caller_missing")
    callee = again(cited[0], tmp_path / "c", top=TOP.replace("call apply", "call spread"),
                   apply=APPLY.replace("subroutine apply", "subroutine spread"))
    assert (callee["status"], callee["reason"]) == ("uncertain", "callee_missing")
    assert callee["candidates"][0]["statement"] == "call spread (j, amount)"


@requires_corpus
def test_a_callee_reached_under_another_name_is_not_missing(cited, tmp_path):
    held = "      module holder\n      contains\n" + APPLY + "      end module holder\n"
    text = TOP.replace("use pool_module\n", "use pool_module\n        use holder, only : put => apply\n").replace(
        "call apply", "call put")
    found = again(cited[0], tmp_path, top=text, apply=held)
    assert (found["status"], found["reason"]) == ("uncertain", "other_names")


def test_an_unusable_citation_is_uncertain(tree, cited):
    whole = cited[0]
    edited = {**whole, "statement": "call apply (j, 0.)"}
    for bad, reason in (({}, "incomplete_citation"), (None, "incomplete_citation"), (edited, "altered_citation"),
                        (reseal(edited), "altered_citation"),
                        (reseal({**whole, "location": {"file": "top.f90"}}), "incomplete_citation"),
                        ({key: value for key, value in whole.items() if key != "anchor"}, "incomplete_citation")):
        found = recheck_call(bad, *tree)
        assert (found["status"], found["reason"], found["claim_still_holds"]) == ("uncertain", reason, None)
    assert recheck_call(whole, tree[0], None)["reason"] == "source_not_supplied"


# ---------------------------------------------------------------- the switch

def test_a_switch_keeps_default_documents_and_tests_apart(tree):
    found = switch_report(*tree, "cc%pet")
    assert (found["default"]["value"], found["default"]["at"]) == (0, "pool_module.f90:3")
    assert [(row["value"], row["at"]) for row in found["documented"]] == [
        (0, "pool_module.f90:4"), (1, "pool_module.f90:5"), (5, "pool_module.f90:6")]
    choice = next(row for row in found["observed"] if row["construct"] == "select case")
    assert [row["at"] for row in choice["branches"]] == ["other_work.f90:5", "other_work.f90:6"]  # the empty one too
    differences = {(row["difference"], row.get("value")) for row in found["differences"]}
    assert differences == {("documented_not_tested", 5), ("tested_not_documented", 7), ("select_without_default", None)}
    assert {"configured_value", "executed_branch"} <= {row["gap"] for row in found["gaps"]}
    assert "configured" not in found["default"]


@requires_corpus
def test_switch_rejects_an_import_renamed_to_look_like_the_switch(tmp_path):
    foreign = """\
      module other_module
        use pool_module, only: switches
        type (switches) :: different
      end module other_module
      subroutine wrong
        use other_module, only: cc => different
        implicit none
        integer :: n
        if (cc%pet == 97) cc%pet = 98
        n = cc%pet
        cc = cc
        open(902,file='wrong.dat')
        read(902,*) cc
      end subroutine wrong
"""
    ix, src = build(tmp_path / "source", foreign=foreign)
    report = switch_report(ix, src, "cc%pet")
    assert report["module"] == "pool_module"
    assert {item["procedure"] for item in report["observed"]} == {"apply", "other_work"}
    assert {item["procedure"] for item in report["pointers"]["investigator"]["watch"]} == {"apply", "other_work"}
    assert report["inputs"] == report["assigned"] == report["other_uses"] == []
    assert report["pointers"]["dataselector"]["columns"] == []
    assert not any(item.get("value") == 97 for item in report["differences"])
    assert not any(item["gap"] == "whole_record" for item in report["gaps"])
    other = switch_report(ix, src, "different%pet")
    assert [item["procedure"] for item in other["observed"]] == ["wrong"]
    assert other["inputs"][0]["file"] == "wrong.dat"
    assert other["assigned"][0]["procedure"] == other["other_uses"][0]["procedure"] == "wrong"
    assert any(item["gap"] == "whole_record" for item in other["gaps"])


@requires_corpus
def test_switch_resolves_chained_renames_and_ignores_local_shadows(tmp_path):
    relay = """\
      module relay
        use pool_module, only: first => cc
      end module relay
      subroutine using_alias
        use relay, only: chosen => first
        implicit none
        if (chosen%pet == 5) chosen%pet=1
        select case (chosen%pet)
        case (6)
        end select
      end subroutine using_alias
      subroutine local_copy
        use pool_module, only: switches
        implicit none
        type(switches) :: cc
        if (cc%pet == 97) cc%pet=99
      end subroutine local_copy
      subroutine takes_argument(cc)
        use pool_module, only: switches
        implicit none
        type(switches) :: cc
        if (cc%pet == 98) cc%pet=99
      end subroutine takes_argument
"""
    report = switch_report(*build(tmp_path / "source", relay=relay), "cc%pet")
    assert report["status"] == "reported"
    renamed = [row for row in report["observed"] if row.get("local_path") == "chosen%pet"]
    assert len(renamed) == 2
    assert [item["procedure"] for item in report["assigned"]] == ["using_alias"]
    assert {item["value"] for item in report["differences"] if "value" in item} == {6, 7}
    assert report["counts"]["observed"]["total"] == 4


@requires_corpus
def test_switch_does_not_guess_between_two_modules(tmp_path):
    spare = SECOND_POOL.replace("integer :: pet = 0", "integer :: pet = 9")
    changed = OTHER.replace("use pool_module", "use spare_module")
    ix, src = build(tmp_path / "source", spare=spare, other_work=changed)
    ambiguous = switch_report(ix, src, "cc%pet")
    assert ambiguous["reason"] == "ambiguous_declaration"
    assert {d["via"][0]["module"] for d in ambiguous["candidates"]} == {"pool_module", "spare_module"}
    assert "observed" not in ambiguous
    assert switch_report(ix, src, "cc%pet", module="absent")["status"] == "uncertain"
    for name, default, routine in [("POOL_MODULE", 0, "apply"), ("spare_module", 9, "other_work")]:
        result = switch_report(ix, src, "cc%pet", module=name)
        assert result["module"] == name.lower() and result["default"]["value"] == default
        assert [row["procedure"] for row in result["observed"]] == [routine]
    facts = tmp_path / "swatplus-facts.json"
    save_snapshot(ix, facts)
    save_rhs(ix, tmp_path / "swatplus-rhs.json")
    output = tmp_path / "switch.json"
    assert main(["switch", "cc%pet", "--module", "spare_module", "--source", str(src),
                 "--facts", str(facts), "--out", str(output)]) == 0
    assert json.loads(output.read_bytes()) == result


@requires_corpus
def test_switch_columns_use_the_readers_imports(tmp_path):
    source = """\
      module alternate
        type other_codes
          integer :: padding
          integer :: pet
        end type other_codes
        type(other_codes) :: choices
      end module alternate
      subroutine read_original
        use pool_module, only: cc
        open(901,file='both.dat')
        read(901,*) cc
      end subroutine read_original
      subroutine read_renamed
        use alternate, only: cc => choices
        open(902,file='both.dat')
        read(902,*) cc
      end subroutine read_renamed
"""
    ix, src = build(tmp_path / "source", readers=source)
    for variable, proc, position in [("cc%pet", "read_original", 1), ("choices%pet", "read_renamed", 2)]:
        result = switch_report(ix, src, variable)
        entry, = result["inputs"]
        assert entry["procedure"] == proc
        pointer, = result["pointers"]["dataselector"]["columns"]
        assert pointer["record_read_at"] == entry["at"]
        assert pointer["position"] == position


@requires_corpus
def test_switch_ambiguous_use_withholds_every_site(tmp_path):
    routine = """\
      subroutine disputed
        use pool_module
        use spare_module
        if (cc%pet == 98) cc%pet = 99
        open(902,file='mixed.dat')
        read(902,*) cc
      end subroutine disputed
"""
    ix, src = build(tmp_path / "source", spare=SECOND_POOL, disputed=routine)
    result = switch_report(ix, src, "cc%pet", module="pool_module")
    assert any(row["gap"] == "binding" and row["at"].startswith("disputed.f90:") for row in result["gaps"])
    assert result["inputs"] == result["assigned"] == []
    assert all(row["procedure"] != "disputed" for row in result["observed"])
    assert result["pointers"]["dataselector"]["columns"] == []


@requires_corpus
def test_a_switch_test_that_cannot_be_read_is_a_gap(tmp_path):
    text = OTHER.replace("select case (cc%pet)", "select case (cc%pet + 1)")
    found = switch_report(*build(tmp_path / "a", other_work=text, apply=APPLY.replace("/= 1", "/= jj")), "cc%pet")
    assert sum(row["gap"] == "value" for row in found["gaps"]) == 2
    assert all("branches" not in row and not row.get("tests") for row in found["observed"])
    assert switch_report(*build(tmp_path / "b"), "cc%nothing")["reason"] == "undeclared"


# ------------------------------------------------------------------ the call

def test_an_argument_is_followed_through_every_site(tree):
    found = follow_call(*tree, "apply", dummy="kg", budgets=("bud",))
    assert [(row["at"], row["carried_by"][0]["actual"], row["carried_by"][0]["by"]) for row in found["calls"]] == [
        ("top.f90:8", "amount", "position"), ("top.f90:11", "2. * amount", "keyword")]
    assert [row["target"] for row in found["carried"]] == ["sol(jj)%no3", "bud(jj)%fert"]
    pair = found["pairs"][0]
    assert (pair["role"], pair["basis"], pair["pool"]["at"], pair["other"]["at"]) == (
        "budget", "same_term", "apply.f90:7", "apply.f90:8")
    assert [row["kind"] for row in found["other_uses"]] == ["condition"]


def test_a_caller_variable_is_found_under_its_new_name(tree):
    found = follow_call(*tree, "apply", variable="amount", caller="top")
    assert found["inside"] == [{"path": "kg", "through": ["argument"]}]
    assert [row["carried_by"][0]["relation"] for row in found["calls"]] == ["same", "in_expression"]
    assert [row["carried_by"][0]["can_change_actual"] for row in found["calls"]] == [False, False]


def test_a_shared_pool_is_set_beside_its_budget(tree):
    found = follow_call(*tree, "apply", variable="sol%no3", budgets=("bud",))
    assert found["inside"] == [{"path": "sol%no3", "through": ["shared"]}]
    assert [row["operation"] for row in found["updates"]] == ["accumulates", "accumulates"]
    assert found["updates"][1]["bounded_by"].startswith("max")
    loss = next(row for row in found["pairs"] if row["other"]["target"] == "bud(jj)%denit")
    assert loss["shared_terms"] == [{"term": "wdn", "pool_sign": "-", "other_sign": "+"}]
    assert loss["same_guards"] is False  # the pool's update is conditional, the budget's is not
    assert any(row["gap"] == "balance" for row in found["gaps"])
    assert found["onward"] == []  # other_work touches nh4 only


def test_a_value_the_routine_never_receives_is_not_followed(tree):
    found = follow_call(*tree, "other_work", variable="amount", caller="top")
    assert found["inside"] == [] and any(row["gap"] == "path" for row in found["gaps"])
    assert follow_call(*tree, "apply", dummy="no")["reason"] == "unknown_argument"
    ambiguous = follow_call(*tree, "apply", variable="sol%nh4", budgets=("bud",))
    assert ambiguous["updates"][0]["operation"] == "unresolved" and ambiguous["pairs"] == []
    assert any(row["gap"] == "operation" for row in ambiguous["gaps"])


@requires_corpus
def test_a_flux_set_again_between_pool_and_budget_is_shown(tmp_path):
    text = APPLY.replace("        bud(jj)%denit =", "        wdn = 0.\n        bud(jj)%denit =")
    found = follow_call(*build(tmp_path / "a", apply=text), "apply", variable="sol%no3", budgets=("bud",))
    loss = next(row for row in found["pairs"] if row["other"]["target"] == "bud(jj)%denit")
    assert loss["set_between"] == [13]


@requires_corpus
def test_a_local_name_hides_the_shared_pool(tmp_path):
    text = APPLY.replace("        real :: wdn\n", "        real :: wdn\n        type (soil) :: sol(9)\n")
    found = follow_call(*build(tmp_path / "a", apply=text), "apply", variable="sol%no3")
    assert found["inside"] == [] and found["updates"] == []


@requires_corpus
def test_a_contained_routine_sees_its_hosts_names(tmp_path):
    inner = "      contains\n        subroutine inner (t)\n          real, intent (in) :: t\n" \
            "          wdn = max (0., t)\n          sol(1)%no3 = sol(1)%no3 + wdn * t\n        end subroutine inner\n"
    text = APPLY.replace("        if (kg > 3.) call other_work\n", "        call inner (kg)\n" + inner)
    index, folder = build(tmp_path / "a", apply=text)
    found = follow_call(index, folder, "inner", variable="wdn")
    assert found["inside"] == [] and [row["at"] for row in found["calls"]] == ["apply.f90:15"]
    assert [row["target"] for row in follow_call(index, folder, "inner", dummy="t")["carried"]] == ["wdn", "sol(1)%no3"]
    assert follow_call(index, folder, "inner", variable="sol%no3")["inside"]
    hidden = text.replace("        real :: wdn\n", "        real :: wdn\n        type (soil) :: sol(9)\n")
    assert follow_call(*build(tmp_path / "b", apply=hidden), "inner", variable="sol%no3")["inside"] == []


# ------------------------------------------------------- what a name stands for

LIBRARY = """\
module tables
  implicit none
  real :: rate(2) = [4., 9.]
  real :: grid(2) = [5., 7.]
end module tables
module utilities
  implicit none
  interface choose
    module procedure other
  end interface choose
contains
  real function rate(i)
    integer, intent(in) :: i
    rate = 99.
  end function rate
  real function other(i)
    integer, intent(in) :: i
    other = 77.
  end function other
end module utilities
module relay
  use utilities
  implicit none
end module relay
module closed
  use utilities
  implicit none
  private
  real, public :: spare = 1.
end module closed
real function tax(i)
  integer, intent(in) :: i
  tax = 55.
end function tax
"""
#: Declarations, the statements around ``x = ...``, the claimed function, the
#: value gfortran computes, and what the check must say.
MEANINGS = [
    ("use utilities, only: rate", "x = rate(2)", "rate", 99, "call_found"),
    ("use utilities", "x = rate(2)", "rate", 99, "call_found"),
    ("use relay", "x = rate(2)", "rate", 99, "call_found"),
    ("use tables, held => rate\n  use utilities", "x = rate(2)", "rate", 99, "call_found"),
    ("use closed\n  use tables", "x = rate(2)", "rate", 9, "not_a_procedure"),
    ("use tables, only: rate", "x = rate(2)", "rate", 9, "not_a_procedure"),
    ("use tables", "x = rate(2)", "rate", 9, "not_a_procedure"),
    ("use tables, only: rate => grid", "x = rate(2)", "rate", 7, "not_a_procedure"),
    ("use utilities, only: rate => other", "x = rate(2)", "rate", 77, "other_target"),
    ("use utilities, held => rate, rate => other", "x = rate(2)", "rate", 77, "other_target"),
    ("use utilities, only: rate => choose", "x = rate(2)", "rate", 77, "unresolved_name"),
    ("real, dimension(2) :: rate = [1., 3.]", "x = rate(2)", "rate", 3, "not_a_procedure"),
    ("use tables, only: grid", "associate (rate => grid)\n  x = rate(2)\n  end associate", "rate", 7, "unresolved_name"),
    ("real, external :: tax", "x = tax(2)", "tax", 55, "call_found"),
    ("real :: tax", "x = tax(2)", "tax", 55, "call_found"),
    ("use tables, only: tax => rate", "x = tax(2)", "tax", 9, "not_a_procedure"),
    ("use utilities, only: tax => rate", "x = tax(2)", "tax", 99, "other_target"),
    ("real, external :: tax", "block\n  real :: tax(2)\n  tax = 6.\n  x = tax(2)\n  end block", "tax", 6,
     "unresolved_name"),
]


def meanings_source() -> str:
    """One program with a routine per row of ``MEANINGS``, printing what each computes."""
    routines = "".join(f"subroutine try_{n}(x)\n  {uses}\n  real, intent(out) :: x\n  {body}\nend subroutine try_{n}\n"
                       for n, (uses, body, *_) in enumerate(MEANINGS))
    calls = "".join(f"  call try_{n}(x)\n  print *, x\n" for n in range(len(MEANINGS)))
    return f"{LIBRARY}{routines}program main\n  real :: x\n{calls}end program main\n"


@pytest.fixture(scope="module")
def meanings(tmp_path_factory):
    if not _corpus_available():
        pytest.skip("no swatplus-reference-corpus")
    return build(tmp_path_factory.mktemp("names") / "swat", names=meanings_source())


@pytest.mark.parametrize("number", range(len(MEANINGS)))
def test_a_call_counts_only_where_the_name_means_that_function(meanings, number):
    _, _, callee, _, reason = MEANINGS[number]
    lines = meanings_source().splitlines()
    start = lines.index(f"subroutine try_{number}(x)")
    line = next(at for at, text in enumerate(lines[start:], start + 1) if f"x = {callee}(2)" in text)
    found = check_call(*meanings, f"try_{number}", callee, f"names.f90:{line}")
    assert (found["status"], found["reason"]) == ("supported" if reason == "call_found" else "uncertain", reason)
    if reason != "call_found":
        assert "citation" not in found and found["evidence"][0]["at"] == f"names.f90:{line}"
        assert found["bound_to"]["through"] or found["bound_to"]["at"]
    flow = follow_call(*meanings, callee, dummy="i", caller=f"try_{number}")
    assert (flow["status"], flow.get("reason")) == (
        ("reported", None) if reason == "call_found" else ("uncertain", reason)) and ("updates" in flow) == (
        reason == "call_found")


PAY = """\
module first
  implicit none
contains
  subroutine pay(value)
    real :: value
    value = 11.
  end subroutine pay
end module first
module second
  implicit none
contains
  subroutine pay_more(value)
    real :: value
    value = 29.
  end subroutine pay_more
end module second
subroutine route(value)
  use first, only: pay
  implicit none
  real :: value
  call pay(value)
end subroutine route
"""
RENAMED = PAY.replace("use first, only: pay", "use second, only: pay => pay_more")


@requires_corpus
def test_a_renamed_import_is_not_the_routine_of_that_name(tmp_path):
    direct, renamed = build(tmp_path / "a", pay=PAY), build(tmp_path / "b", pay=RENAMED)
    citation = check_call(*direct, "route", "pay", "pay.f90:21")["citation"]
    assert citation["callee_owner"] == "first" and recheck_call(citation, *direct)["status"] == "unchanged"
    assert follow_call(*direct, "pay", dummy="value", caller="route")["updates"][0]["statement"] == "value = 11."
    again_ = recheck_call(citation, *renamed)
    assert (again_["status"], again_["reason"], again_["claim_still_holds"]) == ("uncertain", "other_target", None)
    assert (again_["bound_to"]["name"], again_["bound_to"]["at"]) == ("pay_more", "pay.f90:12")
    assert again_["bound_to"]["through"][0]["statement"] == "use second, only: pay => pay_more"
    for caller in ("route", ""):  # its only call is refused, so the unrelated routine is not described
        flow = follow_call(*renamed, "pay", dummy="value", caller=caller)
        assert (flow["status"], flow["reason"]) == ("uncertain", "other_target") and "updates" not in flow
    assert any(row["gap"] == "other_names" for row in follow_call(*renamed, "pay_more", dummy="value")["gaps"])


@requires_corpus
def test_the_same_name_in_another_module_is_not_the_same_routine(tmp_path):
    citation = check_call(*build(tmp_path / "a", pay=PAY), "route", "pay", "pay.f90:21")["citation"]
    moved = PAY.replace("subroutine pay\n", "subroutine old\n").replace("subroutine pay(", "subroutine old(").replace(
        "pay_more", "pay").replace("use first", "use second")
    found = recheck_call(citation, *build(tmp_path / "b", pay=moved))
    assert (found["status"], found["reason"], found["bound_to"]["declared_in"]) == ("uncertain", "other_target", "second")


@requires_corpus
def test_a_function_that_became_an_array_is_not_unchanged(tmp_path):
    text = LIBRARY + "subroutine evaluate(x)\n  use utilities, only: rate\n  real :: x\n  x = rate(2)\nend subroutine\n"
    line = len(text.splitlines()) - 1
    citation = check_call(*build(tmp_path / "a", names=text), "evaluate", "rate", f"names.f90:{line}")["citation"]
    found = recheck_call(citation, *build(tmp_path / "b", names=text.replace("use utilities, only", "use tables, only")))
    assert (found["status"], found["reason"], found["bound_to"]["kind"]) == (
        "uncertain", "not_a_procedure", "module_variable")


@requires_corpus
@pytest.mark.parametrize("uses", ["use vendor", "use pool_module\n#ifdef FAST\n        use holder, only : apply\n#endif",
                                  "use pool_module, only : apply"])
def test_an_import_that_cannot_be_read_leaves_the_call_open(tmp_path, uses):
    held = "      module holder\n        real :: apply(3)\n      end module holder\n"
    text = TOP.replace("use pool_module", uses)
    line = next(at for at, row in enumerate(text.splitlines(), 1) if "call apply (j, amount)" in row)
    found = check_call(*build(tmp_path / "a", top=text, holder=held), "top", "apply", f"top.f90:{line}")
    assert (found["status"], found["reason"]) == ("uncertain", "unresolved_name")


@requires_corpus
def test_the_next_call_is_resolved_too(tmp_path):
    held = "      module holder\n      contains\n        subroutine fake\n        end subroutine fake\n      end module holder\n"
    other = OTHER.replace("%nh4", "%no3")
    plain = follow_call(*build(tmp_path / "a", other_work=other), "apply", variable="sol%no3")
    assert [(row["callee"], row["shares"]) for row in plain["onward"]] == [("other_work", ["sol%no3"])]
    text = APPLY.replace("use pool_module\n", "use pool_module\n        use holder, only : other_work => fake\n")
    found = follow_call(*build(tmp_path / "b", other_work=other, apply=text, holder=held), "apply", variable="sol%no3")
    assert found["onward"] == []
    assert [row["reason"] for row in found["gaps"] if row["gap"] == "onward"] == ["other_target"]


SECOND_POOL = MODULE.replace("pool_module", "spare_module").replace("switches", "switches2").replace(
    "type soil", "type soil2").replace("(soil)", "(soil2)").replace("budget", "budget2")


@requires_corpus
@pytest.mark.parametrize("variable, top, apply, inside, gap", [
    # Seen by both, plainly, restricted or renamed on either side.
    ("sol%no3", "", "", [("sol%no3", "shared")], None),
    ("sol%no3", "", ", only : sol, bud, cc", [("sol%no3", "shared")], None),
    ("sol%no3", "", ", store => sol", [("store%no3", "shared")], None),
    ("pond%no3", ", pond => sol", "", [("sol%no3", "shared")], None),
    # Not seen by the routine, or not by the caller.
    ("sol%no3", "", ", only : bud, cc", [], "path"),
    ("sol%no3", ", only : cc", "", [("sol%no3", "module")], "not_visible"),
    # Components that do not exist.
    ("sol%no4", "", "", [], "component"), ("sol%no3%deep", "", "", [], "component"),
    # Another module's variable of the same name.
    ("sol%no3", "", ", only : bud, cc\n        use spare_module, only : sol", [], "path"),
    ("sol%no3", "", "\n        use spare_module", [], "shared_variable"),
])
def test_a_pool_is_shared_only_where_both_routines_see_it(tmp_path, variable, top, apply, inside, gap):
    routine = APPLY.replace("use pool_module", f"use pool_module{apply}")
    if "store" in apply:
        routine = routine.replace("sol(jj)", "store(jj)")
    index, folder = build(tmp_path / "a", top=TOP.replace("use pool_module", f"use pool_module{top}"), apply=routine,
                          spare=SECOND_POOL)
    found = follow_call(index, folder, "apply", variable=variable, caller="top", budgets=("bud",))
    assert [(row["path"], *row["through"]) for row in found["inside"]] == inside
    assert {row["shared"] for row in found["calls"]} == {inside[0][1] == "shared" if inside else False}
    assert gap is None or gap in {row["gap"] for row in found["gaps"]}
    assert len(found["updates"]) == (2 if inside else 0)
    assert any(row["role"] == "budget" for row in found["pairs"]) is bool(inside)


@requires_corpus
def test_a_module_routine_shares_its_hosts_variable(tmp_path):
    text = "module host\n  implicit none\n  private\n  public :: outer\n  real :: pool = 0.\ncontains\n" \
           "  subroutine outer\n    call inner(2.)\n  end subroutine outer\n" \
           "  subroutine inner(t)\n    real, intent(in) :: t\n    pool = pool + t\n  end subroutine inner\nend module host\n"
    found = follow_call(*build(tmp_path / "a", host=text), "inner", variable="pool")
    assert found["inside"] == [{"path": "pool", "through": ["shared"]}] and len(found["updates"]) == 1
    assert check_call(*build(tmp_path / "b", host=text), "outer", "inner", "host.f90:8")["status"] == "supported"


# -------------------------------------------------------- the command, release

def test_the_command_answers_in_json(tree, tmp_path, capsys):
    index, folder = tree
    facts = tmp_path / "swatplus-facts.json"
    save_snapshot(index, facts)
    save_rhs(index, tmp_path / "swatplus-rhs.json")
    common = ["--facts", str(facts), "--source", str(folder)]
    first, second = tmp_path / "call.json", tmp_path / "again.json"
    assert main(["call", "top", "apply", "top.f90:8", *common, "--out", str(first)]) == 0
    assert main(["recheck", str(first), *common, "--guidance", "--out", str(second)]) == 0
    answer = json.loads(second.read_text(encoding="utf-8"))
    assert answer["status"] == "unchanged" and answer["guidance"]
    assert "guidance" not in json.loads(first.read_text(encoding="utf-8"))
    assert main(["follow", "apply", "--dummy", "kg", *common, "--section", "calls", "--limit", "1"]) == 0
    page = json.loads(capsys.readouterr().out)
    assert page["counts"]["calls"] == {"total": 2, "shown": 1, "omitted": 1, "next_offset": 1}
    assert main(["call", "top", "other_work", "top.f90:8", *common, "--out", str(first)]) == 0
    with pytest.raises(SystemExit) as stop:
        main(["recheck", str(first), *common])
    assert stop.value.code == 2 and "without a citation" in capsys.readouterr().err


@requires_release
def test_the_pilots_on_the_release():
    index = load_bundled_snapshot()
    source = PinnedSource.open(index, SOURCE)
    assert check_call(index, source, "hru_control", "et_pot", "hru_control.f90:297")["status"] == "supported"
    switch = switch_report(index, source)
    assert [row["value"] for row in switch["documented"]] == [0, 1, 2]
    undocumented = next(row for row in switch["differences"] if row["difference"] == "tested_not_documented")
    assert (undocumented["value"], undocumented["at"]) == (3, ["basin_read_cc.f90:30", "et_pot.f90:273"])
    assert switch["pointers"]["dataselector"]["columns"][0]["position"] == 3
    repeated = follow_call(index, source, "curno", variable="cn2", caller="cal_parm_select")
    assert repeated["counts"]["calls"]["total"] == 6
    assert {row["path"] for row in repeated["inside"]} == {"cn2", "cnn"}
    pool = follow_call(index, source, "nut_nminrl", variable="soil1%mn%no3", budgets=("hnb_d",))
    assert {(row["pool"]["at"], row["other"]["at"]) for row in pool["pairs"] if row["role"] == "budget"} == {
        ("nut_nminrl.f90:130", "nut_nminrl.f90:134"), ("nut_nminrl.f90:186", "nut_nminrl.f90:188")}
    assert "nut_nminrl.f90:172" in {row["at"] for row in pool["unpaired"] if row["side"] == "pool"}
    uptake = follow_call(index, source, "nuts", variable="pl_mass%tot%n", caller="pl_nup")
    assert uptake["inside"] == [{"path": "u1", "through": ["argument"]}]
    assert [(row["at"], row["shared"]) for row in uptake["calls"]] == [("pl_nup.f90:107", False)]
    assert all(row["gap"] != "two_names" for row in uptake["gaps"])
    for unseen in ("bsn_cc%pet", "bsn_cc%no_such_component", "pl_mass%tot%no_such_component"):
        found = follow_call(index, source, "nuts", variable=unseen, caller="pl_nup")
        assert found["inside"] == [] and not any(row["shared"] or row["carried_by"] for row in found["calls"])
