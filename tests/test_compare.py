"""Comparing two versions' facts: what counts as a change, and what must not.

Most tests edit one fact of the bundled release and compare it with itself, so
exactly one thing differs and everything else is a negative control. They need
neither parser nor source. The last group builds two small source trees.
"""

from __future__ import annotations

import copy
import itertools
import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from tamandua.index import (
    Field, IOUse, Read, WriterStatement, build_source_index, compare_indexes, save_rhs, save_snapshot,
)
from tamandua.index.compare import (
    COMPARED, NOT_COMPARED, PARTIAL, PREDICTED, SECTIONS, SURROUNDINGS, _align, _differs, _pair, _same_value, _Site, spelled,
)
from tamandua.index.compare_cli import main, render_markdown
from tamandua.index.dataset_check import DatasetCheckError, compare_dataset, dataselector
from tamandua.mcp.server import load_bundled_snapshot

CORPUS = os.environ.get("SWATPLUS_REFERENCE_CORPUS")
FAKE = Path(__file__).parent / "fixtures" / "fake_dataselector.py"
PEST = "pesticide.pes"


def _corpus_available() -> bool:
    try:
        import swatplus_reference  # noqa: F401
    except ImportError:
        return bool(CORPUS and (Path(CORPUS) / "src").is_dir())
    return True


requires_corpus = pytest.mark.skipif(
    not _corpus_available(), reason="no swatplus-reference-corpus (set SWATPLUS_REFERENCE_CORPUS)")


# ------------------------------------------------------------------ helpers

def release(*files: str):
    """The bundled release, reading only ``files`` when any are named."""
    index = load_bundled_snapshot()
    if files:
        kept = {name: index.io_by_file[name] for name in files}
        index.io_by_file.clear()
        index.io_by_file.update(kept)
    return index


def shift(index, procedure: str, by: int) -> None:
    """Move one routine down its file, as inserting lines above it would."""
    name = procedure.lower()

    def site(text: str) -> str:
        owner, _, line = text.rpartition(":")
        return f"{owner}:{int(line) + by}" if owner.lower() == name else text

    for uses in index.io_by_file.values():
        uses[:] = [replace(use, line=use.line + by) if use.procedure.lower() == name else use for use in uses]
    for table in (index.writer_statements, index.reads, index.copies, index.comparisons, index.loops):
        for items in table.values():
            items[:] = [replace(item, line=item.line + by, **(
                {"end_line": item.end_line + by} if getattr(item, "end_line", None) else {}))
                if item.procedure.lower() == name else item for item in items]
    for sites in index.writers.values():
        sites[:] = [site(item) for item in sites]
    for proc in index.procedures.values():
        proc.called_at = [site(item) for item in proc.called_at]
    context = index.contexts[name]
    context.start, context.end = context.start + by, context.end + by
    context.regions = [replace(
        item, line=item.line + by, body_start=item.body_start + by, body_end=item.body_end + by,
        prior_tests_false=tuple(replace(test, line=test.line + by) for test in item.prior_tests_false))
        for item in context.regions]
    context.ambiguous = [replace(item, line=item.line + by, end_line=item.end_line + by) for item in context.ambiguous]


def pest_type(index):
    return index.derived_type("pesticide_db")


def component(index, name: str):
    return next(item for item in pest_type(index).fields if item.name == name)


def redeclare(index, name: str, old: str, new: str) -> None:
    item = component(index, name)
    assert old in item.declaration
    item.declaration = item.declaration.replace(old, new)
    item.vartype = item.declaration.partition("::")[0].split(",")[0].strip()


def inputs(old, new, file: str = PEST) -> dict:
    report = compare_indexes(old, new, sections=["inputs"])["inputs"]
    return next((row for row in report["files"] if file in (row["file"], row.get("old_file"))), report)


def changes(row: dict) -> list[dict]:
    return [item for record in row["records"] for item in record["changes"]]


# ----------------------------------------------------------------- spelling

def test_spelling_ignores_what_fortran_ignores_and_nothing_else():
    assert spelled("IF (A .EQ. B)") == spelled("if(a==b)")
    assert spelled("x = 'A b'") != spelled("x = 'a b'")
    assert spelled("x = 'a .eq. b'") != spelled("x = 'a == b'")
    assert spelled("a - b") != spelled("a + b")
    assert _same_value("0.", "0.0") and _same_value("1.d-3", "0.001") and _same_value(None, None)
    assert not _same_value("0.", "1.") and not _same_value(None, "0.") and not _same_value('"A"', '"a"')


# ---------------------------------------------------------------- identity

def test_a_version_compared_with_itself_has_no_changes():
    report = compare_indexes(release(), release(), sections=["inputs", "writers", "guards"])
    assert {item["status"] for item in report["comparability"]["sections"].values()} == {COMPARED}
    assert set(report["inputs"]["summary"]["files"]) == {"unchanged", "not_comparable"}
    assert report["writers"]["summary"]["variables"] == 0
    assert report["writers"]["summary"]["matched_same_line"] > 20_000
    assert report["guards"]["changes"] == report["guards"]["calls"] == []
    assert any("one version compared with itself" in note for note in report["comparability"]["notes"])
    assert report["old"]["source_commit"] and report["old"]["parser_commit"] and report["old"]["index_format"] == "12"


# ------------------------------------------------------------------ inputs

def test_a_moved_read_is_not_a_changed_read():
    old, new = release(PEST), release(PEST)
    shift(new, "pest_parm_read", 40)
    report = compare_indexes(old, new, sections=["inputs", "writers", "guards"])
    assert report["inputs"]["files"] == []
    (moved,) = report["inputs"]["moved"]
    was, now = (int(moved["records"][0][side].rpartition(":")[2]) for side in ("old", "new"))
    assert moved["file"] == PEST and now == was + 40
    assert report["writers"]["variables"] == [] and report["writers"]["summary"]["matched_moved"] > 0
    assert report["guards"]["changes"] == [] and report["guards"]["calls"] == []


def test_a_new_column_is_a_change_even_when_the_read_also_moved():
    old, new = release(PEST), release(PEST)
    shift(new, "pest_parm_read", 40)
    fields = pest_type(new).fields
    fields.insert(3, Field("pesticide_db", "extra", "real", None, "new", "pesticide_data_module.f90:9", "real :: extra = 1."))
    new.reads["pestdb%extra"] = [Read("pest_apply", 12, "assignment")]
    row = inputs(old, new)
    (record,) = row["records"]
    (change,) = record["changes"]
    assert row["status"] == "changed" and row["affects"] == ["read"] and record["moved"]
    assert change["change"] == "added" and change["new"]["path"] == "pestdb%extra"
    assert change["new"]["position"] == record["first_changed_position"] and change["new"]["default"] == "1."
    assert record["columns_shifted"] == len(fields) - 4
    assert record["affected_rows"].startswith("every line")
    assert change["downstream"]["label"] == PREDICTED and change["downstream"]["read_by"] == ["pest_apply"]


@pytest.mark.parametrize("edit, kind, affects", [
    (lambda index: redeclare(index, "koc", "real", "integer"), "type", "read"),
    (lambda index: redeclare(index, "koc", "= 0.", "= 5."), "default", "default"),
    (lambda index: setattr(component(index, "koc"), "description", "something else"), "documentation", "documentation"),
    (lambda index: setattr(component(index, "koc"), "name", "kd"), "replaced", "read"),
    (lambda index: pest_type(index).fields.pop(), "removed", "read"),
])
def test_each_kind_of_column_change_is_told_apart(edit, kind, affects):
    old, new = release(PEST), release(PEST)
    edit(new)
    if kind == "replaced":
        redeclare(new, "kd", "koc", "kd")
    row = inputs(old, new)
    assert [(item["change"], item["affects"]) for item in changes(row)] == [(kind, affects)]
    assert row["status"] == ("documentation_only" if kind == "documentation" else "changed")


TIME = "time.sim"


def _reorder(index, order) -> None:
    """Read ``time.sim``'s five columns in another order; ``x`` is a new one."""
    uses = index.io_by_file[TIME]
    at = next(k for k, use in enumerate(uses) if use.op == "read" and len(use.fields) == 5)
    fields = uses[at].fields
    uses[at] = replace(uses[at], fields=tuple(fields[k] if isinstance(k, int) else k for k in order))


def _moves(found: list[dict]) -> list[tuple[int, int]]:
    return [(item["old"]["position"], item["new"]["position"]) for item in found if item["change"] == "reordered"]


def test_every_permutation_lists_exactly_the_columns_that_changed_position():
    base = release(TIME)
    paths = [column.lower() for column in next(
        use.fields for use in base.io_by_file[TIME] if use.op == "read" and len(use.fields) == 5)]
    new = release(TIME)
    original = list(new.io_by_file[TIME])
    for order in itertools.permutations(range(5)):
        new.io_by_file[TIME][:] = original
        _reorder(new, order)
        row = inputs(base, new, TIME)
        expected = {(old + 1, at + 1) for at, old in enumerate(order) if old != at}
        if not expected:
            assert row["unchanged"] == [TIME]
            continue
        (record,) = row["records"]
        assert set(_moves(record["changes"])) == expected and len(record["changes"]) == len(expected), order
        assert all(paths[item["old"]["position"] - 1] == item["old"]["path"].lower() == item["new"]["path"].lower()
                   for item in record["changes"])
        assert record["columns_shifted"] == 0
        assert [(item["position"], item["old"].lower(), item["new"].lower()) for item in record["positions_changed"]] == [
            (at + 1, paths[at], paths[old]) for at, old in enumerate(order) if old != at]


@pytest.mark.parametrize("old, new, reordered, shifted, replaced, removed, added", [
    ("abcde", "xabcde", [], 5, [], [], [0]),  # an insertion only shifts
    ("abcde", "bcde", [], 4, [], [0], []),  # so does a removal
    ("abcde", "xbacde", [(0, 2)], 3, [], [], [0]),  # b still is value 2, though a went round it
    ("abcde", "xcbade", [(0, 3), (2, 1)], 3, [], [], [0]),
    ("abcde", "cdxba", [(0, 4), (1, 3), (2, 0), (3, 1)], 0, [], [4], [2]),
    ("abcde", "abxde", [], 0, [(2, 2)], [], []),
    ("abcde", "axyde", [], 0, [(1, 1), (2, 2)], [], []),
    ("abcde", "abxyde", [], 2, [], [2], [2, 3]),  # one became two: no telling which replaced it
    ("abcde", "exbda", [(0, 4), (4, 0)], 1, [], [2], [1]),  # b only shifts, d stays value 4
    ("abc", "xyz", [], 0, [(0, 0), (1, 1), (2, 2)], [], []),
    ("", "ab", [], 0, [], [], [0, 1]),
])
def test_shifts_are_not_reorders(old, new, reordered, shifted, replaced, removed, added):
    found = _align(list(old), list(new))
    assert all(old[a] == new[c] for a, c in found.kept) and not found.repeated
    assert all(a != c for a, c in found.reordered)
    assert (sorted(found.reordered), len(found.shifted), found.replaced, found.removed, found.added) == (
        reordered, shifted, replaced, removed, added)


@pytest.mark.parametrize("old, new, repeated", [
    ("dda", "dda", []), ("dda", "xdda", []),  # nothing changed, or everything shifted
    ("dadb", "ddab", [([0, 2], [0, 1])]),  # which d moved is not known; a did
    ("dab", "dadb", [([0], [0, 2])]), ("dadb", "adb", [([0, 2], [1])]),  # nor which came or went
])
def test_copies_of_one_column_are_never_told_apart(old, new, repeated):
    found = _align(list(old), list(new))
    assert found.repeated == repeated
    assert all(old[a] != "d" for a, _ in found.reordered) and not found.removed
    assert found.added == ([0] if new.startswith("x") else [])
    assert not found.reordered or found.reordered == {(1, 2)}


def test_a_column_read_twice_is_reported_by_all_its_positions():
    old, new = release(TIME), release(TIME)
    _reorder(new, (0, 1, 0, 2, 3, 4))
    (record,) = inputs(old, new, TIME)["records"]
    (change,) = record["changes"]
    assert (change["change"], change["old_positions"], change["new_positions"]) == ("repeated_column", [1], [1, 3])
    assert record["columns_shifted"] == 3 and "not known" in change["reason"]
    text = render_markdown(compare_indexes(old, new, sections=["inputs"]))
    assert "was read at values 1 and is now read at values 1, 3" in text


@pytest.mark.parametrize("before, after", [("= 0.", "= 0.0"), ("real", "REAL"), ("::", " :: ")])
def test_respelling_a_declaration_is_not_a_change(before, after):
    old, new = release(PEST), release(PEST)
    redeclare(new, "koc", before, after)
    assert inputs(old, new)["unchanged"] == [PEST]


def test_a_repeat_change_is_reported():
    old, new = release(PEST), release(PEST)
    for index, count in ((old, "nlyr"), (new, "nlyr2")):
        redeclare(index, "koc", "real", f"real, dimension({count})")
    (change,) = changes(inputs(old, new))
    assert (change["change"], change["old"]["repeat"], change["new"]["repeat"]) == ("repeat", "nlyr", "nlyr2")


def test_skipping_another_header_line_is_reported():
    old, new = release(PEST), release(PEST)
    uses = new.io_by_file[PEST]
    row = next(use for use in uses if use.op == "read" and use.fields[0].startswith("pestdb"))
    header = [use for use in uses if use.op == "read" and use.line < row.line][-1]
    uses.append(replace(header, line=header.line, fields=("header2",)))
    new.procedure("pest_parm_read").locals.append(replace(
        next(item for item in new.procedure("pest_parm_read").locals if item.name == "header"), name="header2"))
    found = inputs(old, new)
    before = found["lines_before_data"]
    assert len(before["new"]) == len(before["old"]) + 1 and found["affects"] == ["read"]


LINKED = ("hru-data.hru", "landuse.lum")


def _land_use(index):
    return next(item for item in index.comparisons["hru_read"] if "land_use_mgt" in item.left + item.right)


def test_a_link_is_only_removed_when_its_comparison_is():
    old, new = release(*LINKED), release(*LINKED)
    new.comparisons["hru_read"].remove(_land_use(new))
    (change,) = changes(inputs(old, new, "hru-data.hru"))
    assert (change["change"], change["old"]["file"]) == ("link_removed", "landuse.lum")
    assert change["old"]["evidence"] == ["hru_read.f90:71"]


def test_a_link_whose_target_cannot_be_read_is_not_called_removed():
    """Release 62.0.0 reads plants.plt directly; dev reads each line as text."""
    old, new = release(*LINKED), release(*LINKED)
    uses = new.io_by_file["landuse.lum"]
    uses[:] = [replace(use, fields=("header",)) if use.op == "read" else use for use in uses]
    row = inputs(old, new, "hru-data.hru")
    (change,) = changes(row)
    assert change["change"] == "link_not_determined" and "landuse.lum is still read" in change["reason"]
    assert inputs(old, new, "landuse.lum")["status"] == "not_comparable"


def _buffer(index) -> None:
    """Read each row into ``header`` first, then take it apart."""
    uses = index.io_by_file[PEST]
    row = next(use for use in uses if use.op == "read" and use.fields[0].startswith("pestdb"))
    # The line after the release's read is a one-line IF, which would guard it.
    uses[uses.index(row)] = replace(row, fields=("header",), line=row.line - 1)
    index.io_by_file["unit_header"] = [IOUse("unit_header", "read", "header", row.procedure, row.line, row.fields)]


def test_a_row_read_through_a_buffer_is_still_the_same_columns():
    old, new = release(PEST), release(PEST)
    _buffer(new)
    row = inputs(old, new)
    (change,) = changes(row)
    assert row["status"] == "changed" and change["change"] == "read_form" and change["new"] == "through header"
    assert row["records"][0]["new"]["buffered"] == "header"
    pest_type(new).fields.pop(2)
    assert {item["change"] for item in changes(inputs(old, new))} == {"read_form", "removed"}


def test_a_buffer_shared_by_two_files_is_not_attributed():
    old, new = release(PEST, "urban.urb"), release(PEST, "urban.urb")
    _buffer(new)
    new.io_by_file["urban.urb"].append(IOUse("urban.urb", "read", "108", "pest_parm_read", 40, ("header",)))
    assert inputs(old, new)["status"] == "not_comparable"


def test_a_renamed_file_is_only_ever_possible():
    old, new = release(PEST), release(PEST)
    uses = [replace(use, file="pesticide.new") for use in new.io_by_file.pop(PEST)]
    new.io_by_file["pesticide.new"] = uses
    row = inputs(old, new)
    assert row["status"] == "possible_rename" and "pest_parm_read" in row["basis"] and row["file"] == "pesticide.new"
    # Two candidates: neither is chosen.
    new.io_by_file["pesticide.two"] = [replace(use, file="pesticide.two") for use in uses]
    report = compare_indexes(old, new, sections=["inputs"])["inputs"]
    assert report["summary"]["files"] == {"added": 2, "removed": 1}
    removed = next(item for item in report["files"] if item["status"] == "removed")
    assert [item["file"] for item in removed["possibly_now"]] == ["pesticide.new", "pesticide.two"]


# ------------------------------------------------------- writers and guards

def _site(line: int, text: str, guard: str = "", status: str = "available") -> _Site:
    return _Site("p", line, f"p.f90:{line}", text, spelled(text), status, (guard,) if guard else ())


def test_statements_are_matched_by_text_and_guards_never_by_line():
    pairs, gone, came, _ = _pair([_site(1, "x = 0", "if(a)"), _site(9, "x = 0", "if(b)")],
                                 [_site(1, "x = 0", "if(b)"), _site(30, "x = 0", "if(a)")])
    assert sorted((old.line, new.line) for old, new, _ in pairs) == [(1, 30), (9, 1)] and not gone and not came


def test_an_uneven_repeat_does_not_claim_a_guard_change():
    pairs, gone, came, repeated = _pair([_site(1, "x = 0", "if(a)")],
                                        [_site(1, "x = 0", "if(b)"), _site(5, "x = 0", "if(c)")])
    assert pairs == [] and len(gone) == 1 and len(came) == 2 and repeated


def _statement(index, variable: str, procedure: str) -> tuple[list, int]:
    items = index.writer_statements[variable]
    return items, next(k for k, item in enumerate(items) if item.procedure == procedure)


def _writers(old, new, **filters) -> dict:
    return compare_indexes(old, new, sections=["writers", "guards"], **filters)


def test_a_changed_assignment_shows_both_statements_and_a_labelled_prediction():
    old, new = release(), release()
    items, at = _statement(new, "db_mx%pestparm", "pest_parm_read")
    items[at] = replace(items[at], raw="db_mx%pestparm = imax + 1")
    (row,) = _writers(old, new)["writers"]["variables"]
    (change,) = row["changes"]
    assert (row["variable"], row["scope"], change["change"]) == ("db_mx%pestparm", "shared", "changed")
    assert change["new"]["statement"] == "db_mx%pestparm = imax + 1" and change["old"]["at"] == change["new"]["at"]
    assert row["downstream"]["label"] == PREDICTED and row["downstream"]["read_sites"] > 0


def test_respacing_an_assignment_is_not_a_change():
    old, new = release(), release()
    items, at = _statement(new, "db_mx%pestparm", "pest_parm_read")
    items[at] = replace(items[at], raw=items[at].raw.upper().replace(" ", "   "))
    assert _writers(old, new)["writers"]["variables"] == []


def test_a_changed_condition_is_a_guard_change_not_a_new_assignment():
    old, new = release(), release()
    context = new.contexts["hru_carbon_output"]
    at = next(k for k, item in enumerate(context.regions) if "end_yr" in item.statement)
    context.regions[at] = replace(context.regions[at], statement="if (time%end_yr == 2) then")
    report = _writers(old, new, procedure="hru_carbon_output")
    assert report["writers"]["variables"] == []
    found = [item for item in report["guards"]["changes"] if item["of"] == "assignment"]
    assert found and all(item["guards_changed"] and not item["loops_changed"] for item in found)
    around = report["writers"]["summary"]["matched_surroundings"]
    assert around["same_line"]["guards_changed"] == len(found) and around["moved"]["total"] == 0
    # One edited IF, however many statements it surrounds.
    (condition,) = report["guards"]["conditions"]
    assert condition["statements"] == len(report["guards"]["changes"]) > 1
    assert (condition["old"], condition["new"]) == (["if (time%end_yr == 1)"], ["if (time%end_yr == 2)"])


def _around(report: dict) -> dict:
    around = report["writers"]["summary"]["matched_surroundings"]
    for tally in around.values():
        assert tally["total"] == sum(tally[name] for name in SURROUNDINGS)
    assert (around["same_line"]["total"], around["moved"]["total"]) == tuple(
        report["writers"]["summary"][key] for key in ("matched_same_line", "matched_moved"))
    return around


@pytest.mark.parametrize("by, place, other", [(0, "same_line", "moved"), (40, "moved", "same_line")])
def test_same_text_is_split_by_what_became_of_its_surroundings(by, place, other):
    """The review's case: a moved statement whose condition changed did not only move."""
    old, new = release(), release()
    shift(new, "hru_carbon_output", by)
    report = _writers(old, new, procedure="hru_carbon_output")
    total = _around(report)[place]["total"]
    assert total > 1 and _around(report)[place]["same"] == total and _around(report)[other]["total"] == 0
    context = new.contexts["hru_carbon_output"]
    at = next(k for k, item in enumerate(context.regions) if "end_yr" in item.statement)
    context.regions[at] = replace(context.regions[at], statement="if (time%end_yr == 2) then")
    report = _writers(old, new, procedure="hru_carbon_output")
    tally = _around(report)[place]
    assert 0 < tally["guards_changed"] < total and tally["same"] == total - tally["guards_changed"]
    assert tally["guards_changed"] == sum(item["of"] == "assignment" for item in report["guards"]["changes"])
    text = render_markdown(report)
    assert "only moved" not in text and "Same text is not the same behaviour" in text
    del new.contexts["hru_carbon_output"]
    tally = _around(_writers(old, new, procedure="hru_carbon_output"))[place]
    assert tally["not_determined"] == total == tally["total"] and tally["same"] == 0


def test_partly_known_surroundings_are_never_confirmed_the_same():
    whole, part = _site(1, "x = 0", "if(a)"), _site(1, "x = 0", "if(a)", "partial")
    assert _differs(whole, whole) == {"guards_changed": False, "loops_changed": False}
    assert _differs(whole, part) is None and _differs(part, part) is None
    assert _differs(part, _site(1, "x = 0", "if(b)"))["guards_changed"]


def test_a_moved_read_with_unknown_conditions_does_not_claim_the_same_guards():
    old, new = release(PEST), release(PEST)
    shift(new, "pest_parm_read", 40)
    del new.contexts["pest_parm_read"]
    report = compare_indexes(old, new, sections=["inputs"])
    assert report["inputs"]["moved"][0]["records"][0]["guards_not_determined"]
    text = render_markdown(report)
    assert "is not determined: `pesticide.pes`" in text and "Only the line of the read statement moved" not in text


# time_read.f90:30, `if (time%step <= 0) time%step = 1`.
STEP = {"sections": ["guards"], "variable": "time%step"}


def _edit_step(index, condition: str = "", value: str = "") -> None:
    context = index.contexts["time_read"]
    items, at = _statement(index, "time%step", "time_read")
    line = items[at].line
    whole = items[at].raw
    changed = whole.replace("<= 0", condition or "<= 0").replace("time%step = 1", value or "time%step = 1")
    items[at] = replace(items[at], raw=changed)
    if condition:
        k = next(k for k, item in enumerate(context.regions) if item.line == line)
        context.regions[k] = replace(context.regions[k], statement=changed)


def test_an_assignment_edited_with_its_condition_is_in_the_guards_report():
    old, new = release(), release()
    _edit_step(new, "< 0", "time%step = 2")
    report = compare_indexes(old, new, **STEP)["guards"]
    (change,) = report["changes"]
    assert (change["matched_by"], change["guards_changed"], change["loops_changed"]) == ("only_one_left", True, False)
    assert (change["old"]["statement"], change["new"]["statement"]) == ("time%step = 1", "time%step = 2")
    (condition,) = report["conditions"]
    assert (condition["old"], condition["new"]) == (["if (time%step <= 0)"], ["if (time%step < 0)"])
    assert (condition["statements"], condition["statements_also_changed"]) == (1, 1)
    pairs = report["summary"]["pairs"]["assignment"]
    assert pairs["only_one_left"]["guards_changed"] == pairs["only_one_left"]["total"] == 1
    assert pairs["same_text"]["guards_changed"] == 0 and report["unpaired"] == []
    # The writers section says the same thing once, as a changed statement.
    both = _writers(old, new, variable="time%step")
    (row,) = both["writers"]["variables"]
    assert [(item["change"], item["guards_changed"]) for item in row["changes"]] == [("changed", True)]
    assert both["guards"]["changes"] == [change] and _around(both)["same_line"]["guards_changed"] == 0


@pytest.mark.parametrize("condition, value, same_text, only_one_left", [
    ("< 0", "", 1, 0), ("", "time%step = 2", 0, 0), ("", "", 0, 0)])
def test_editing_only_one_of_the_two_is_not_a_joint_edit(condition, value, same_text, only_one_left):
    old, new = release(), release()
    _edit_step(new, condition, value)
    report = compare_indexes(old, new, **STEP)["guards"]
    pairs = report["summary"]["pairs"]["assignment"]
    assert (pairs["same_text"]["guards_changed"], pairs["only_one_left"]["guards_changed"]) == (same_text, only_one_left)
    assert pairs["only_one_left"]["total"] == (1 if value else 0) and len(report["changes"]) == same_text


def test_several_edited_assignments_are_not_paired_but_are_mentioned():
    old, new = release(), release()
    items, at = _statement(old, "time%step", "time_read")
    items.append(replace(items[at], line=items[at].line + 1, raw="time%step = 7"))
    _edit_step(new, "< 0", "time%step = 2")
    report = compare_indexes(old, new, **STEP)
    (case,) = report["guards"]["unpaired"]
    assert (len(case["old"]), len(case["new"]), case["surroundings"]) == (2, 1, "differ")
    assert report["guards"]["changes"] == [] and report["guards"]["summary"]["unpaired"] == {
        "removed": 2, "added": 1, "groups_whose_surroundings_may_have_changed": 1}
    assert "which became which is not known" in render_markdown(report)


def test_a_relocated_assignment_under_another_condition_is_a_guard_change():
    old, new = release(), release()
    items, at = _statement(new, "time%step", "time_read")
    items[at] = WriterStatement("pest_apply", new.contexts["pest_apply"].start + 1, "time%step = 1")
    del new.procedures["time_read"]
    report = compare_indexes(old, new, **STEP)["guards"]
    (change,) = report["changes"]
    assert change["matched_by"] == "same_text_other_routine" and change["guards_changed"]
    assert report["conditions"][0]["old_procedure"] == "time_read"
    # Seen from either routine, and from no other.
    for procedure, count in (("time_read", 1), ("pest_apply", 1), ("hru_read", 0)):
        assert len(compare_indexes(old, new, **STEP, procedure=procedure)["guards"]["changes"]) == count


def test_unknown_surroundings_are_counted_not_compared():
    old, new = release(), release()
    del new.contexts["pest_parm_read"]
    report = _writers(old, new, procedure="pest_parm_read")["guards"]
    assert report["changes"] == [] and report["not_determined"]["by_procedure"]["pest_parm_read"] > 0


def test_a_statement_moves_between_routines_only_when_one_of_them_went_away():
    old, new = release(), release()
    for table in (new.writer_statements["db_mx%pestparm"],):
        table[:] = [WriterStatement("pest_apply", 20, item.raw) for item in table]
    (row,) = _writers(old, new)["writers"]["variables"]
    assert sorted(item["change"] for item in row["changes"]) == ["added", "removed"]
    del new.procedures["pest_parm_read"]
    (row,) = _writers(old, new, variable="db_mx%pestparm")["writers"]["variables"]
    assert [item["change"] for item in row["changes"]] == ["relocated"]


# --------------------------------------------------------------- operators

def _operators(old, new) -> dict:
    return compare_indexes(old, new, sections=["operators"], procedure="carbon_residue_gl_div")["operators"]


def test_a_moved_operator_function_is_not_a_changed_effect():
    old, new = release(), release()
    function = new.operators.functions["carbon_residue_gl_div"]
    function.line, function.end_line = function.line + 9, function.end_line + 9
    function.body = [(line + 9, text) for line, text in function.body]
    report = _operators(old, new)
    assert report["summary"]["functions"] == {"moved": 1}
    assert report["functions"] == report["findings"] == report["uses"] == []


def test_a_field_an_operator_starts_to_divide_is_a_changed_effect():
    """62.0.0 never assigns ``plant_root_c``; a version that does is a change."""
    old, new = release(), release()
    function = new.operators.functions["carbon_residue_gl_div"]
    root, argument = function.result, function.arguments[0][0]
    scalar = function.arguments[1][0]
    function.body.append((function.end_line, f"{root}%plant_root_c = {argument}%plant_root_c / {scalar}"))
    report = _operators(old, new)
    (item,) = report["functions"]
    (field,) = item["fields"]
    assert (field["field"], field["change"], field["old"]["status"], field["new"]["operations"]) == (
        "plant_root_c", "effect", "missing", ["divide"])
    assert item["downstream"]["label"] == PREDICTED and item["downstream"]["records"]
    assert ("removed", "missing_assignment", "plant_root_c") in {
        (row["change"], row["kind"], row["field"]) for row in report["findings"]}


def test_a_function_that_can_no_longer_be_followed_is_not_a_changed_effect():
    old, new = release(), release()
    function = new.operators.functions["carbon_residue_gl_div"]
    function.body.insert(0, (function.line + 1, "if (const < 1.) return"))
    report = _operators(old, new)
    (item,) = report["functions"]
    assert item["change"] == "not_determined" and report["summary"]["functions"] == {"not_determined": 1}
    assert {field["change"] for field in item["fields"]} == {"not_determined"}


# ----------------------------------------------------------- comparability

def test_facts_from_different_parsers_are_refused_unless_allowed():
    old, new = release(PEST), release(PEST)
    new.provenance = replace(new.provenance, parser_commit="0" * 40)
    report = compare_indexes(old, new)
    assert all(report[name] is None for name in SECTIONS)
    assert {item["status"] for item in report["comparability"]["sections"].values()} == {NOT_COMPARED}
    assert "Not compared" in render_markdown(report)
    allowed = compare_indexes(old, new, sections=["inputs"], allow_parser_mismatch=True)
    assert allowed["comparability"]["sections"]["inputs"]["status"] == PARTIAL and allowed["inputs"]["unchanged"] == [PEST]


@pytest.mark.parametrize("version, compared", [
    ("11", dict.fromkeys(SECTIONS, PARTIAL)),
    ("8", {"inputs": PARTIAL, "writers": PARTIAL, "guards": PARTIAL, "operators": NOT_COMPARED}),
    ("7", {"inputs": PARTIAL, "writers": PARTIAL, "guards": NOT_COMPARED, "operators": NOT_COMPARED}),
    ("6", {"inputs": PARTIAL, "writers": NOT_COMPARED, "guards": NOT_COMPARED, "operators": NOT_COMPARED}),
    ("3", dict.fromkeys(SECTIONS, NOT_COMPARED)),
    ("x", dict.fromkeys(SECTIONS, NOT_COMPARED)),
])
def test_older_facts_compare_only_what_they_hold(version, compared):
    old, new = release(PEST), release(PEST)
    old.provenance = replace(old.provenance, format_version=version)
    report = compare_indexes(old, new)
    found = report["comparability"]["sections"]
    assert {name: item["status"] for name, item in found.items()} == compared
    assert all((report[name] is None) == (status == NOT_COMPARED) for name, status in compared.items())
    assert all(item["reasons"] for item in found.values())


def test_writers_left_out_of_older_facts_are_given_as_a_reason():
    old, new = release(PEST), release(PEST)
    reasons = lambda: " ".join(compare_indexes(old, new)["comparability"]["sections"]["writers"]["reasons"])
    assert "brackets inside a subscript" not in reasons()
    old.provenance = replace(old.provenance, format_version="11")
    assert "brackets inside a subscript need" in reasons()


def test_facts_without_statements_do_not_say_nothing_changed():
    old, new = release(PEST), release(PEST)
    new.writer_statements.clear()
    report = compare_indexes(old, new, sections=["writers", "guards"])
    assert report["writers"] is None and report["guards"] is None
    assert "swatplus-rhs.json" in report["comparability"]["sections"]["writers"]["reasons"][0]


def test_an_unknown_section_is_an_error():
    with pytest.raises(ValueError, match="choose from"):
        compare_indexes(release(PEST), release(PEST), sections=["outputs"])


# --------------------------------------------------------------------- CLI

@pytest.fixture
def saved(tmp_path):
    new = release()
    pest_type(new).fields.insert(3, Field("pesticide_db", "extra", "real", None, "new", "p.f90:9", "real :: extra = 1."))
    facts = save_snapshot(new, tmp_path / "new" / "swatplus-facts.json")
    save_rhs(new, facts.parent / "swatplus-rhs.json")
    return facts


def test_the_cli_defaults_to_the_bundled_release_and_writes_both_forms(saved, tmp_path, capsys):
    out = tmp_path / "report.json"
    assert main(["--new", str(saved), "--section", "inputs", "--json", "--out", str(out), "--expect-old", "de210d64"]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["comparison_format"] == "2" and len(report["new"]["facts"]["sha256"]) == 64
    assert report["new"]["facts"]["rhs_sha256"]
    assert [row["file"] for row in report["inputs"]["files"] if row["status"] == "changed"] == [PEST]
    capsys.readouterr()
    assert main(["--new", str(saved), "--section", "inputs", "--file", PEST]) == 0
    text = capsys.readouterr().out
    assert "*added*: value 4 `pestdb%extra`" in text and "Neither version was run" in text


def test_cli_failures_have_their_own_exit_codes(saved, tmp_path, capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["--new", str(saved), "--expect-new", "0000000"])
    assert stopped.value.code == 2 and "not 0000000" in capsys.readouterr().err
    with pytest.raises(SystemExit) as stopped:
        main(["--new", str(tmp_path / "absent.json")])
    assert stopped.value.code == 2
    assert main(["--new", str(saved), "--section", "inputs", "--file", "nosuch.file"]) == 1
    assert "nothing in either version matches" in capsys.readouterr().err
    (saved.parent / "swatplus-rhs.json").unlink()
    assert main(["--new", str(saved), "--section", "writers"]) == 1
    assert "carry no statements" in capsys.readouterr().err


def _save(index, folder: Path) -> str:
    facts = save_snapshot(index, folder / "swatplus-facts.json")
    save_rhs(index, folder / "swatplus-rhs.json")
    return str(facts)


def test_the_guards_filter_finds_a_joint_edit_and_exits_0(tmp_path, capsys):
    new = release()
    _edit_step(new, "< 0", "time%step = 2")
    arguments = ["--new", _save(new, tmp_path / "new"), "--section", "guards"]
    assert main([*arguments, "--variable", "time%step"]) == 0
    text = capsys.readouterr().out
    assert "`if (time%step <= 0)` is now `if (time%step < 0)`" in text and "(1 also edited)" in text
    assert "`time%step = 1` is now" in text and "| assignment, text also changed | 0 | 1 |" in text
    assert main([*arguments, "--variable", "no%such"]) == 1
    assert "nothing in either version matches" in capsys.readouterr().err


def test_the_guards_filter_matches_an_assignment_that_was_only_added(tmp_path, capsys):
    new = release()
    new.writer_statements["time%brand_new"] = [WriterStatement("time_read", 31, "time%brand_new = 1")]
    new.writers["time%brand_new"] = ["time_read:31"]
    assert main(["--new", _save(new, tmp_path / "new"), "--section", "guards", "--variable", "time%brand_new"]) == 0
    assert "0 removed and 1 added assignments have no counterpart" in capsys.readouterr().out


# ----------------------------------------------------------------- dataset

@pytest.fixture
def dataset(tmp_path):
    """Three pesticides: the last line has only the release's sixteen values."""
    folder = tmp_path / "data"
    folder.mkdir()
    wide, narrow = " ".join(["1"] * 20), " ".join(["1"] * 16)
    (folder / PEST).write_text(f"title\nheader\n{wide}\n{wide}\n{narrow}\n")
    (folder / "file.cio").write_text(f"{PEST}\nurban.urb\nabsent.file\n")
    (folder / "urban.urb").write_text(f"title\nheader\n{wide} {wide}\n")
    return folder


def _pair_of_versions(column: bool = True):
    old, new = release(PEST, "urban.urb"), release(PEST, "urban.urb")
    new.provenance = replace(new.provenance, source_commit="b" * 40)
    if column:
        pest_type(new).fields.insert(3, Field("pesticide_db", "extra", "real", None, "new", "p.f90:9", "real :: extra = 1."))
    return old, new, compare_indexes(old, new, sections=["inputs"])


def test_a_new_column_names_the_files_and_rows_it_affects(dataset):
    old, new, report = _pair_of_versions()
    with dataselector(FAKE, node=sys.executable) as check:
        found = compare_dataset(report, old, new, dataset, check)
    (row,) = found["files"]
    assert row["file"] == PEST and row["affected"] == {"rows": 3, "which": "every data line"}
    place = row["source"]["positions"][0]
    assert place["first_changed_position"] == 4 and place["columns_shifted"] == 13
    assert [(item["change"], item["new_position"]) for item in place["values"]] == [("added", 4)]
    assert place["now_fills"][0]["new"] == "pestdb%extra" and place["now_fills"][-1] == {
        "position": 17, "old": None, "new": place["now_fills"][-2]["old"]}
    assert (row["old"]["outcome"], row["new"]["outcome"], row["new"]["needed"]) == ("match", "short", 17)
    assert [item["line"] for item in row["new"]["short_lines"]] == [5]
    assert found["unaffected"] == ["urban.urb", "absent.file"]
    assert found["summary"]["rows_read_differently"] == 3 and "unverified" in found["notes"][0]


def test_rows_that_still_parse_into_other_variables_are_called_out(dataset):
    (dataset / PEST).write_text("title\nheader\n" + " ".join(["1"] * 20) + "\n")
    old, new, report = _pair_of_versions()
    with dataselector(FAKE, node=sys.executable) as check:
        found = compare_dataset(report, old, new, dataset, check)
    assert found["files"][0]["silent"] and found["summary"]["silent"] == [PEST]
    assert not found["files"][0]["verdict_changed"]


@pytest.fixture(scope="module")
def versions():
    """One comparison, shared by tests that only replace provenance on copies."""
    return _pair_of_versions()


def _unreachable(arguments):
    raise AssertionError("DataSelector was asked")


@pytest.mark.parametrize("side", ["old", "new"])
@pytest.mark.parametrize("field, key", [
    ("source_fingerprint", "source_fingerprint"), ("source_commit", "source_commit"),
    ("parser_commit", "parser_commit"), ("format_version", "index_format")])
@pytest.mark.parametrize("where", ["other", "index", "report", "both"])
def test_a_report_about_other_indexes_is_refused_before_dataselector_is_asked(tmp_path, versions, side, field, key, where):
    old, new = copy.copy(versions[0]), copy.copy(versions[1])
    report = {**versions[2], side: dict(versions[2][side])}
    index = old if side == "old" else new
    if where != "report":
        index.provenance = replace(index.provenance, **{field: "other" if where == "other" else None})
    if where in ("report", "both"):
        report[side][key] = None
    with pytest.raises(DatasetCheckError, match=f"not about the same versions: the {side} {key} is "):
        compare_dataset(report, old, new, tmp_path, _unreachable)


def test_two_working_trees_at_one_commit_are_told_apart(dataset):
    old, new, _ = _pair_of_versions()
    new.provenance = replace(new.provenance, source_commit=old.provenance.source_commit, source_fingerprint="edited")
    report = compare_indexes(old, new, sections=["inputs"])
    for pair in ((old, old), (new, new), (new, old)):
        with pytest.raises(DatasetCheckError, match="source_fingerprint"):
            compare_dataset(report, *pair, dataset, _unreachable)
    with dataselector(FAKE, node=sys.executable) as check:
        assert compare_dataset(report, old, new, dataset, check)["summary"]["files_read_differently"] == 1


@pytest.mark.parametrize("key", ["comparison_format", "layout_format"])
def test_a_report_in_another_format_is_refused(dataset, key):
    old, new, report = _pair_of_versions()
    report[key] = "0"
    with pytest.raises(DatasetCheckError, match=key):
        compare_dataset(report, old, new, dataset, _unreachable)


def test_the_dataset_report_says_what_each_displaced_value_fills_now(dataset):
    (dataset / "file.cio").write_text(f"{TIME}\n")
    (dataset / TIME).write_text("title\nheader\n1 2 3 4 5\n")
    old, new = release(TIME), release(TIME)
    _reorder(new, (2, 1, 0, 3, 4))
    report = compare_indexes(old, new, sections=["inputs"])
    with dataselector(FAKE, node=sys.executable) as check:
        report["dataset"] = found = compare_dataset(report, old, new, dataset, check)
    assert found["summary"]["silent"] == [TIME] and found["summary"]["rows_read_differently"] == 1
    (place,) = found["files"][0]["source"]["positions"]
    assert [(item["change"], item["old_position"], item["new_position"]) for item in place["values"]] == [
        ("reordered", 3, 1), ("reordered", 1, 3)]
    assert place["now_fills"] == [{"position": 1, "old": "time%day_start", "new": "time%day_end"},
                                  {"position": 3, "old": "time%day_end", "new": "time%day_start"}]
    assert "value 1 `time%day_start` -> `time%day_end`; value 3 `time%day_end` -> `time%day_start`" in render_markdown(report)


def test_an_unchanged_layout_affects_no_rows(dataset):
    old, new, report = _pair_of_versions(column=False)
    with dataselector(FAKE, node=sys.executable) as check:
        found = compare_dataset(report, old, new, dataset, check)
    assert found["files"] == [] and found["summary"]["files_read_differently"] == 0


@pytest.mark.parametrize("mode, message", [
    ("old", "this reads dataselector-input-preflight/2"), ("wrong", "did not judge the dataset against the layouts"),
    ("edits", "changed between the two checks")])
def test_answers_that_cannot_be_compared_are_refused(dataset, mode, message):
    (dataset / "MODE").write_text(mode)
    old, new, report = _pair_of_versions()
    with dataselector(FAKE, node=sys.executable) as check, pytest.raises(DatasetCheckError, match=message):
        compare_dataset(report, old, new, dataset, check)


def test_a_server_that_never_answers_does_not_hang_the_comparison(dataset):
    (dataset / "MODE").write_text("hang")
    old, new, report = _pair_of_versions()
    with dataselector(FAKE, node=sys.executable, timeout=3) as check, pytest.raises(DatasetCheckError, match="no answer in 3"):
        compare_dataset(report, old, new, dataset, check)


def test_the_cli_keeps_the_source_comparison_when_the_dataset_check_fails(saved, dataset, tmp_path, capsys):
    arguments = ["--new", str(saved), "--section", "inputs", "--dataset", str(dataset), "--node", sys.executable, "--json"]
    assert main([*arguments, "--dataselector", str(FAKE), "--out", str(tmp_path / "ok.json")]) == 0
    assert json.loads((tmp_path / "ok.json").read_text(encoding="utf-8"))["dataset"]["files"][0]["file"] == PEST
    assert main([*arguments, "--dataselector", str(tmp_path / "none.js"), "--out", str(tmp_path / "bad.json")]) == 1
    report = json.loads((tmp_path / "bad.json").read_text(encoding="utf-8"))
    assert "no DataSelector server" in report["dataset"]["error"] and report["inputs"]["files"]
    assert "dataset check not made" in capsys.readouterr().err


@pytest.mark.skipif(not os.environ.get("SWATPLUS_DATASELECTOR") or not os.environ.get("SWATPLUS_AMES"),
                    reason="needs SWATPLUS_DATASELECTOR (dist/mcp-server.js) and SWATPLUS_AMES")
def test_the_real_dataselector_counts_the_plants_a_new_column_affects(tmp_path):
    folder = tmp_path / "ames"
    shutil.copytree(os.environ["SWATPLUS_AMES"], folder)
    files = ("plants.plt", "parameters.bsn", "tillage.til")
    old, new = release(*files), release(*files)
    fields = new.derived_type("plant_db").fields
    fields.insert(3, Field("plant_db", "extra", "character(len=16)", None, "new", "p.f90:9", 'character(len=16) :: extra = ""'))
    report = compare_indexes(old, new, sections=["inputs"])
    with dataselector(Path(os.environ["SWATPLUS_DATASELECTOR"])) as check:
        found = compare_dataset(report, old, new, folder, check)
    row = next(item for item in found["files"] if item["file"] == "plants.plt")
    lines = [line for line in (folder / "plants.plt").read_text().splitlines()[2:] if line.strip()]
    assert row["affected"]["rows"] == len(lines) and "tillage.til" in found["unaffected"]


# -------------------------------------------------------------- from source

OLD_SOURCE = {"rec_module.f90": """\
      module rec_module
        type rec
          character(len=16) :: name = ""
          real :: a = 0.      !kg |first
          real :: b = 0.      !kg |second
        end type rec
        type (rec), dimension(:), allocatable :: r_d, r_m
        interface operator (/)
          module procedure rec_div
        end interface
      contains
        function rec_div (r1, const) result (r2)
          type (rec), intent (in) :: r1
          real, intent (in) :: const
          type (rec) :: r2
          r2%a = r1%a / const
          r2%b = r1%b / const
        end function rec_div
      end module rec_module
""", "rec_read.f90": """\
      subroutine rec_read
        use rec_module
        implicit none
        character(len=80) :: titldum
        integer :: i, imax, eof
        open (107,file="rec.dat")
        read (107,*,iostat=eof) titldum
        do i = 1, imax
          read (107,*,iostat=eof) r_d(i)
        end do
        call rec_mean (2.)
      end subroutine rec_read
""", "rec_mean.f90": """\
      subroutine rec_mean (yrs)
        use rec_module
        implicit none
        real, intent (in) :: yrs
        if (yrs > 0.) r_m(1) = r_d(1) / yrs
        r_m(1)%a = 1.
      end subroutine rec_mean
"""}


def _build(folder: Path, source: dict[str, str]):
    (folder / "src").mkdir(parents=True)
    for name, text in source.items():
        (folder / "src" / name).write_text(text, encoding="utf-8")
    return build_source_index(folder, Path(CORPUS) if CORPUS else None)


@requires_corpus
def test_comments_blank_lines_and_moves_in_real_source_change_nothing(tmp_path):
    moved = {name: "! a new comment\n\n" + text.replace("r2%b", "\n          ! why\n          r2%b")
             for name, text in OLD_SOURCE.items()}
    report = compare_indexes(_build(tmp_path / "old", OLD_SOURCE), _build(tmp_path / "new", moved))
    assert {item["status"] for item in report["comparability"]["sections"].values()} == {COMPARED}
    assert report["inputs"]["files"] == [] and [item["file"] for item in report["inputs"]["moved"]] == ["rec.dat"]
    assert report["writers"]["variables"] == [] and report["guards"]["changes"] == report["guards"]["calls"] == []
    assert report["operators"]["summary"]["functions"] == {"moved": 1}
    assert report["operators"]["uses"] == report["operators"]["findings"] == []


@requires_corpus
def test_every_section_finds_its_own_change_in_real_source(tmp_path):
    changed = dict(OLD_SOURCE)
    changed["rec_module.f90"] = OLD_SOURCE["rec_module.f90"].replace(
        "          real :: b = 0.", "          integer :: kind = 3 !none |which\n          real :: b = 0.").replace(
        "          r2%b = r1%b / const\n", "")
    changed["rec_mean.f90"] = OLD_SOURCE["rec_mean.f90"].replace("yrs > 0.", "yrs > 1.").replace("%a = 1.", "%a = 2.")
    changed["rec_read.f90"] = OLD_SOURCE["rec_read.f90"].replace(
        "        call rec_mean (2.)", "        if (imax > 0) call rec_mean (2.)")
    report = compare_indexes(_build(tmp_path / "old", OLD_SOURCE), _build(tmp_path / "new", changed))
    (added,) = changes(report["inputs"]["files"][0])
    assert (added["change"], added["new"]["path"], added["new"]["position"], added["new"]["default"]) == (
        "added", "r_d%kind", 3, "3")
    assert [(row["variable"], [item["change"] for item in row["changes"]]) for row in report["writers"]["variables"]
            if row["scope"] == "shared"] == [("r_m%a", ["changed"])]
    assert {(item["of"], item["guards_changed"]) for item in report["guards"]["changes"]} == {
        ("assignment", True), ("call", True)}
    (function,) = report["operators"]["functions"]
    assert {(item["field"], item["change"]) for item in function["fields"]} == {("b", "effect"), ("kind", "field_added")}
