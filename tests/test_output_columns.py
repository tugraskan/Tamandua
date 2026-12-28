"""Tracing a printed column back to the WRITE item that fills it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tamandua.index import (
    DerivedType, Field, IOUse, ModuleVariable, Procedure, Provenance, SourceIndex, load_snapshot,
    save_snapshot, trace_output_column,
)
from tamandua.index.output_columns import check_file, list_output_columns, output_column
from tamandua.index.output_columns_cli import main
from tamandua.index.output_formats import (
    OutputFacts, OutputFormat, Value, file_formats, literal_lines, parse_format, place, read_row, unquote,
)
from tamandua.index.reads import logical_statement_spans
from tamandua.mcp.server import BATCH_SOURCE_TOOLS, handle, load_bundled_snapshot

HEADER = [("day", 6, '"   day"'), ("name", 8, '" name   "'), ("flo", 10, '"       flo"'),
          ("deg", 10, '"       deg"'), ("deg_m", 10, '"       deg"')]
UNITS = [("day", 6, '" "'), ("name", 8, '" "'), ("flo", 10, '"     m^3/s"'), ("deg", 10, '"      tons"'),
         ("deg_m", 10, '"         m"')]
VALUES = [("flo", "m3", "flow"), ("deg", "t", "erosion"), ("deg_m", None, None)]


class Source:
    """A small index: one table with a header, a units row and a data row."""

    def __init__(self, header=HEADER, units=UNITS, values=VALUES, data_format="(i6,2x,a6,3f10.2)",
                 text_format="*", row=("day", "ob(j)%name", "out_d(j)")):
        self.index = SourceIndex(provenance=Provenance(
            source_path="/src", source_commit="abc", source_describe="1.0", source_fingerprint="f",
            generated_at="t", format_version="10", parser_commit=None), output=OutputFacts())
        self.index.procedures["init"] = Procedure("init", None, "init.f90:1-50", "init.f90")
        self.index.procedures["report"] = Procedure("report", None, "report.f90:1-50", "report.f90")
        self.record("hdr_t", "hdr", [(n, f"character(len={w})", t, None, None) for n, w, t in header])
        self.record("unit_t", "hdr_units", [(n, f"character(len={w})", t, None, None) for n, w, t in units])
        self.record("out_t", "out_d", [(n, "real", "0.", u, d) for n, u, d in values], "(:), allocatable")
        self.record("ob_t", "ob", [("name", "character(len=6)", None, None, None)], "(:), allocatable")
        for name in ("day", "j", "n"):
            self.variable(name, "integer")
        self.write("init", 9, "*", "title")
        self.variable("title", "character(len=10)")
        self.write("init", 10, text_format, "hdr")
        self.write("init", 11, text_format, "hdr_units")
        self.write("report", 20, data_format, *row)

    def variable(self, name, vartype, dimension="", initial=None):
        declared = f"{vartype}{', dimension' + dimension if dimension else ''} :: {name}"
        self.index.module_variables["m", name] = ModuleVariable(name, "m", vartype, declared, 1, None, None, initial)

    def record(self, type_name, variable, fields, dimension=""):
        self.index.types[type_name] = DerivedType(type_name, "m", "m.f90:1", [
            Field(type_name, name, vartype, unit, means, f"m.f90:{line}",
                  f"{vartype} :: {name}" + (f" = {initial}" if initial else ""))
            for line, (name, vartype, initial, unit, means) in enumerate(fields, 2)])
        self.variable(variable, f"type ({type_name})", dimension)

    def write(self, procedure, line, format_, *fields, file="out.txt", advance=None):
        self.index.io_by_file[file].append(IOUse(file, "write", "7", procedure, line, fields))
        self.index.output.formats[f"{procedure}:{line}"] = OutputFormat(format_, advance=advance)

    def ask(self, column="", position=None):
        return trace_output_column(self.index, "out.txt", column, position)


def _source(answer):
    match, = answer["matches"]
    source, = match["sources"]
    return match, source


# ----------------------------------------------------------------- formats

@pytest.mark.parametrize("statement, expected", [
    ("write (20,104) a", OutputFormat("(i6)", 3)),
    ("write (20,*) a", OutputFormat("*")),
    ("write(unit=20, fmt='(a,'','',a)', advance='NO') a, b", OutputFormat("(a,',',a)", None, "no")),
    ("if (x(1) > 2) write (20,'(i2)') a", OutputFormat("(i2)")),
    ("write (20,shape) a", OutputFormat("?shape")),
    ("write (20,999) a", OutputFormat("?999")),
    ("write (20) a", OutputFormat("?none")),
])
def test_the_format_a_write_names(statement, expected):
    text = f"subroutine s\n{statement}\n104 format (i6)\nend"
    found = file_formats("s", logical_statement_spans(text))
    assert found == {"s:2": expected}
    assert OutputFormat.decode(expected.encode()) == expected


def test_two_writes_on_one_line_name_no_format():
    found = file_formats("s", logical_statement_spans("write (1,*) a; write (2,'(i2)') b"))
    assert found["s:1"].text == "?several"


def _spans(text, values):
    return [(cell.start, cell.end) for cell in place(text, values).cells]


def test_a_format_places_each_value():
    number, word = Value(), Value("ab", 2, True)
    assert _spans("(2i6,2x,a,f12.3)", [number, number, word, number]) == [(1, 6), (7, 12), (15, 16), (17, 28)]
    assert _spans("(i4,2(1x,a4,f5.1))", [number, word, number, word, number])[-1] == (20, 24)
    # Wider than the value: right-justified. Narrower: cut.
    assert place("(a4,a1)", [word, word]).cells[0].text == "  ab"
    assert place("(a4,a1)", [word, word]).cells[1].text == "a"


def test_a_format_that_runs_out_goes_to_a_new_line():
    cells = place("(i4,2(f5.1))", [Value()] * 5).cells
    assert [cell.record for cell in cells] == [0, 0, 0, 1, 1]


def test_widths_the_source_does_not_fix_are_not_invented():
    assert _spans("(i4,f0.2,i4)", [Value()] * 3) == [(1, 4), (5, None), (None, None)]
    assert _spans("*", [Value("ab", 2, True), Value(), Value("ab", 2, True)]) == [(2, 3), (None, None), (None, None)]
    stopped = place("(i4,100f8.2)", [Value(), Value(repeats=True), Value()])
    assert len(stopped.cells) == 1 and "run time" in stopped.problem
    assert place("(i4,?)", [Value()]).problem


def test_commas_between_values_are_recognised():
    assert place('(*(G0.6,:,","))', [Value()] * 3).delimiter == ","
    assert place("(3i4)", [Value()] * 3).delimiter is None


def test_literals_and_text_held_by_a_format():
    assert unquote("'it''s'") == "it's" and unquote("'a' // 'b'") is None
    assert literal_lines('(4x,"--YIELD--",/,1x," jday",1x," mon")') == ["    --YIELD--", "  jday  mon"]
    assert parse_format("(1p,e12.4)")


# ------------------------------------------------------------------ columns

def answer_sites(source):
    return source.ask("flo")["other_writes"]["at"]


def test_an_ordinary_column_is_traced_with_its_evidence():
    match, source = _source(Source().ask("FLO"))
    assert match["status"] == source["status"] == "resolved"
    assert source["item"] == "out_d%flo" and source["written_as"] == "out_d(j)"
    assert match["printed_unit"]["text"] == "m^3/s" and source["declared_unit"] == "m3"
    assert match["header"]["at"] == "init.f90:10" and match["printed_unit"]["at"] == "init.f90:11"
    assert source["writes"][0]["at"] == "report.f90:20" and source["declared_at"] == "m.f90:2"
    assert answer_sites(Source()) == ["init.f90:9"]
    assert source["checks"] == {"header_fields": 5, "row_fields": 5, "name": "agrees", "characters": "agree"}
    assert source["characters"] == [15, 24]
    # `name` is a character value: it may print blank, which moves a split column.
    assert source["split_on_blanks"]["safe"] is False


def test_a_repeated_label_is_ambiguous_until_a_position_is_given():
    source = Source()
    answer = source.ask("deg")
    assert answer["status"] == "ambiguous" and "4, 5" in answer["reason"]
    assert [m["sources"][0]["item"] for m in answer["matches"]] == ["out_d%deg", "out_d%deg_m"]
    assert [m["printed_unit"]["text"] for m in answer["matches"]] == ["tons", "m"]
    match, chosen = _source(source.ask("deg", 5))
    assert match["status"] == "resolved" and chosen["item"] == "out_d%deg_m"
    assert source.ask("deg", 3)["status"] == "not_found"


def test_a_label_over_another_item_is_a_conflict():
    values = [("cbn", "percent", None), ("deg", None, None), ("flo", None, None)]
    answer = Source(values=values).ask("flo")
    match, source = _source(answer)
    assert answer["status"] == "label_conflict"
    assert source["item"] == "out_d%cbn" and source["label_names"]["item"] == "out_d%flo"
    assert source["label_names"]["position"] == 5


def test_nothing_is_placed_after_a_list_sized_at_run_time():
    source = Source(row=("day", "(out_d(j)%flo, j = 1, n)", "ob(j)%name", "out_d(j)"))
    assert source.ask("day")["status"] == "resolved"
    answer = source.ask("flo")
    assert answer["status"] == "unresolved" and "run time" in answer["reason"]
    assert "item" not in answer["matches"][0]["sources"][0]


@pytest.mark.parametrize("item", ["out_d(:)%flo", "out_d%flo", "made_up(j)", "total(j) + out_d(:)%flo"])
def test_items_of_unknown_size_are_not_counted_as_one(item):
    source = Source(row=("day", "ob(j)%name", item, "out_d(j)"))
    assert source.ask("deg", 4)["status"] == "unresolved"


def test_an_expression_of_single_values_is_one_value():
    source = Source(row=("day", "ob(j)%name", "out_d(j)%flo / 1000.", "out_d(j)%deg", "abs(out_d(j)%deg_m)"))
    match, found = _source(source.ask("deg", 4))
    assert match["status"] == "resolved" and found["item"] == "out_d%deg"
    assert _source(source.ask("flo"))[1]["item"] == "out_d(j)%flo / 1000."


def test_writes_that_differ_are_ambiguous_and_ones_that_agree_are_merged():
    source = Source()
    source.write("report", 30, "(i6,2x,a6,3f10.2)", "day", "ob(j)%name", "out_d(j)")
    assert len(_source(source.ask("flo"))[1]["writes"]) == 2
    source.write("report", 40, "(i6,2x,a6,f10.2)", "day", "ob(j)%name", "out_d(j)%deg")
    answer = source.ask("flo")
    assert answer["status"] != "resolved" and len(answer["matches"][0]["sources"]) == 2


def test_columns_that_drift_apart_are_not_joined_without_a_name():
    renamed = [("a1", None, None), ("a2", None, None), ("a3", None, None)]
    drifted = Source(data_format="(i6,2x,a6,3f30.2)")
    match, source = _source(drifted.ask("deg", 4))
    assert match["status"] == "resolved" and "drift" in source["notes"][0]
    match, source = _source(Source(values=renamed, data_format="(i6,2x,a6,3f30.2)").ask("deg", 4))
    assert match["status"] == "unresolved" and source["candidates"][0]["item"] == "out_d%a2"


def test_a_row_shorter_than_its_header_says_so():
    answer = Source(values=VALUES[:2]).ask("deg", 5)
    assert answer["status"] == "unresolved" and "past" in answer["reason"]


def test_a_header_changed_at_run_time_is_not_read_from_its_default():
    source = Source()
    source.index.writers["hdr%flo"].append("report:5")
    answer = source.ask("flo")
    assert answer["status"] == "unresolved" and "header" in answer["reason"]


def test_rows_left_unfinished_are_not_placed():
    source = Source()
    source.index.output.formats["report:20"] = OutputFormat("(i6,a8,3f10.2)", advance="no")
    assert source.ask("flo")["status"] == "unresolved"


def test_a_shared_unit_and_a_duplicate_type_are_not_trusted():
    source = Source()
    source.index.output.duplicate_types = {"out_t": ["m (m.f90:1)", "other (other.f90:1)"]}
    assert source.ask("flo")["status"] == "resolved"  # `out_d` is declared beside the kept one
    source.index.types["out_t"].module = "other"
    answer = source.ask("flo")
    assert answer["status"] == "unresolved" and "declared in" in answer["reason"]
    source.index.output.shared_units = {"7": ["other.txt", "out.txt"]}
    answer = source.ask("flo")
    assert answer["status"] == "unresolved" and "other.txt" in answer["reason"]


def test_units_rows_shorter_than_the_header_match_only_by_name():
    match, _ = _source(Source(units=UNITS[:4]).ask("deg", 5))
    assert match["printed_unit"]["text"] == "none printed"
    match, _ = _source(Source(units=[UNITS[0], *UNITS[2:]]).ask("flo"))
    assert match["printed_unit"]["status"] == "unresolved"


def test_facts_without_formats_say_so_and_still_load(tmp_path):
    source = Source()
    path = save_snapshot(source.index, tmp_path / "facts.json")
    assert load_snapshot(path).output == source.index.output
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["output"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    old = load_snapshot(path)
    assert old.output is None
    answer = trace_output_column(old, "out.txt", "flo")
    assert answer["status"] == "unresolved" and "format 10" in answer["reason"]


def test_missing_things_and_bad_arguments():
    source = Source()
    assert trace_output_column(source.index, "nothing.txt", "flo")["status"] == "not_found"
    assert "flo" in source.ask("nope")["labels"]
    for arguments in (("", None), ("flo", 0), ("flo", True)):
        with pytest.raises(ValueError):
            source.ask(*arguments)


# -------------------------------------------------------------- a real file

#: As printed: list-directed output starts with a blank, a format does not.
HEAD = " " + "   day" + " name   " + "       flo" + "       deg" + "       deg"
UNIT = " " + " " * 14 + "     m^3/s" + "      tons" + "         m"
ROW = "     1" + "  " + "hru  1" + "      2.50" + "      3.50" + "      4.50"


def _file(tmp_path, *lines):
    path = tmp_path / "out.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_a_real_file_is_measured_and_left_alone(tmp_path):
    index = Source().index
    path = _file(tmp_path, " title", HEAD, UNIT, ROW)
    before = path.read_bytes()
    answer = output_column(index, "out.txt", "deg", 5, path)
    assert answer["evidence"] == "static" and answer["measured"]["evidence"] == "measured"
    assert answer["measured"]["status"] == "header_matches" and answer["measured"]["units_row"] == "matches"
    # The blank in `hru  1` moves a split column; the characters do not move.
    assert answer["measured"]["first_value"] == "4.50" and answer["measured"]["row_line"] == 4
    assert path.read_bytes() == before


def test_a_file_from_another_version_is_reported_not_read(tmp_path):
    index = Source().index
    swapped = _file(tmp_path, " title", HEAD.replace("flo", "vol"), UNIT, ROW)
    answer = check_file(index, "out.txt", swapped, "flo")
    assert answer["status"] == "header_differs" and "first_value" not in answer
    assert answer["labels_differ"] == [{"position": 3, "source": "flo", "file": "vol"}]
    # Nothing of a file that is not this table is handed back.
    other = check_file(index, "out.txt", _file(tmp_path, "private words", "b"), "flo")
    assert other["status"] == "header_not_found" and "private" not in json.dumps(other)
    assert check_file(index, "out.txt", tmp_path / "none.txt", "flo")["status"] == "not_read"
    cut = check_file(index, "out.txt", _file(tmp_path, HEAD, UNIT, ROW[:20]), "flo")
    assert "first_value" not in cut and "not read" in cut["row"]


def _measure(tmp_path, *lines, index=None, column="flo", position=None):
    path = _file(tmp_path, *lines)
    before = path.read_bytes()
    answer = output_column(index or Source().index, "out.txt", column, position, path)
    assert answer["status"] == "resolved" and answer["matches"][0]["sources"][0]["item"].startswith("out_d%")
    assert path.read_bytes() == before
    return answer["measured"]


SECOND = ROW.replace("2.50", "9.75")


@pytest.mark.parametrize("lines, state", [
    ([ROW, SECOND], "differs"),                              # no units row, two data rows
    ([ROW], "differs"),                                      # no units row, one data row
    ([UNIT.replace("m^3/s", "ft3/s"), ROW], "differs"),
    ([UNIT[1:], ROW], "differs"),
    (["", ROW, SECOND], "blank"),
    ([], "missing"),
])
def test_a_line_that_is_not_the_units_row_is_never_passed_over(tmp_path, lines, state):
    measured = _measure(tmp_path, HEAD, *lines)
    assert measured["status"] == "header_matches" and measured["units_row"] == state
    assert "first_value" not in measured and "units" in measured["row"]


def test_a_header_and_units_alone_hold_no_value(tmp_path):
    measured = _measure(tmp_path, HEAD, UNIT)
    assert measured["units_row"] == "matches" and "no data row" in measured["row"]
    measured = _measure(tmp_path, HEAD, UNIT, "", ROW)
    assert "first_value" not in measured and "blank" in measured["row"]


def test_a_table_without_units_and_one_with_blank_units(tmp_path):
    bare = Source().index
    bare.io_by_file["out.txt"] = [use for use in bare.io_by_file["out.txt"] if use.line != 11]
    measured = _measure(tmp_path, HEAD, ROW, SECOND, index=bare)
    assert (measured["units_row"], measured["first_value"], measured["row_line"]) == ("none in source", "2.50", 2)
    # A units row the source does not print is no data row either.
    assert "first_value" not in _measure(tmp_path, HEAD, UNIT, ROW, index=bare)
    blank = Source(units=[(name, width, '" "') for name, width, _ in UNITS]).index
    measured = _measure(tmp_path, HEAD, " " * 45, ROW, index=blank)
    assert (measured["units_row"], measured["first_value"]) == ("matches", "2.50")
    assert "first_value" not in _measure(tmp_path, HEAD, ROW, SECOND, index=blank)


def test_several_possible_units_rows_are_not_chosen_from(tmp_path):
    source = Source()
    source.write("init", 12, "*", "hdr_units")
    measured = _measure(tmp_path, HEAD, UNIT, UNIT, ROW, index=source.index)
    assert measured["units_row"] == "not known" and "first_value" not in measured


@pytest.mark.parametrize("shift", range(1, 21))
def test_a_shifted_row_gives_no_value(tmp_path, shift):
    for row in (" " * shift + ROW, (" " * shift + ROW)[:len(ROW)], ROW[shift:], ROW[shift:].ljust(len(ROW))):
        assert "first_value" not in _measure(tmp_path, HEAD, UNIT, row)


@pytest.mark.parametrize("field", ["", "*" * 10, "word", "1.2.3", "2.50x", "2.5", "2.500", "2,50", "2.50 ", "250",
                                   ".50", "1.50E+00", "02.50", "--2.50", "NaN", "Infinity", "2\t.50"])
def test_a_field_the_format_could_not_print_gives_no_value(tmp_path, field):
    measured = _measure(tmp_path, HEAD, UNIT, ROW[:14] + field.rjust(10) + ROW[24:])
    assert "first_value" not in measured and measured["row"].startswith("not read: ")
    assert not field.strip(" *") or field in ("NaN", "Infinity") or repr(field) not in measured["row"]
    # Damage beside the column counts too: it may have moved it.
    if field not in ("NaN", "Infinity"):
        assert "first_value" not in _measure(tmp_path, HEAD, UNIT, ROW[:24] + field.rjust(10) + ROW[34:])


def test_a_row_cut_or_extended_or_marked_gives_no_value(tmp_path):
    for row in (ROW[:-1], ROW + " ", ROW + "x", ROW[:6] + "xx" + ROW[8:], "!" * len(ROW)):
        assert "first_value" not in _measure(tmp_path, HEAD, UNIT, row)


@pytest.mark.parametrize("name", ["      ", "a b  c", "12.5  ", "\u00e9t\u00e9 "])
@pytest.mark.parametrize("value", ["-22.38", "0.00", "-0.00", "0.50", "1234567.00"])
def test_rows_fortran_does_print_are_read(tmp_path, name, value):
    # The accented name is six bytes and four characters: a width counts bytes.
    row = ROW[:8] + name + value.rjust(10) + ROW[24:]
    assert _measure(tmp_path, HEAD, UNIT, row)["first_value"] == value


def test_a_repeated_label_reads_each_position(tmp_path):
    assert _measure(tmp_path, HEAD, UNIT, ROW, column="deg", position=4)["first_value"] == "3.50"
    assert _measure(tmp_path, HEAD, UNIT, ROW, column="deg", position=5)["first_value"] == "4.50"


CSV = "1,hru  1,2.50000,-3.50000,0.400000E-1"


@pytest.mark.parametrize("row, value", [
    (CSV, "2.50000"), (CSV.replace("2.50000", "-0.00000"), "-0.00000"),
    (CSV.replace("2.50000", "0.123457E+7"), "0.123457E+7"), (CSV.replace("2.50000", "123456."), "123456."),
    (CSV.replace("hru  1", "      "), "2.50000"), (CSV.replace("hru  1", "7.5   "), "2.50000"),
    (CSV.replace("2.50000", "BAD"), None), (CSV.replace("2.50000", "*****"), None),
    (CSV.replace("2.50000", ""), None), (CSV.replace("2.50000", "2"), None),
    (CSV.replace("2.50000", "1.5E+"), None), (CSV.replace("2.50000", "0.1E+999"), None),
    (CSV.replace("2.50000", "NaN"), None), (CSV.replace("-3.50000", "x"), None),
    (CSV.replace("hru  1", "7.5"), None), (CSV.replace("hru  1,", ""), None),
    (CSV.replace("hru  1,", "") + ",", None), ("," + CSV, None), ("," + CSV.rpartition(",")[0], None),
    (CSV + ",", None), ("1", None),
])
def test_a_delimited_row_is_checked_the_same_way(tmp_path, row, value):
    commas = '(*(G0.6,:,","))'
    index = Source(data_format=commas, text_format=commas).index
    head = ",".join(text[1:-1].ljust(width)[:width] for _, width, text in HEADER)
    unit = ",".join(text[1:-1].ljust(width)[:width] for _, width, text in UNITS)
    assert _measure(tmp_path, head, unit, row, index=index).get("first_value") == value
    assert "first_value" not in _measure(tmp_path, head, row, row, index=index)


@pytest.mark.parametrize("text, printed, wrong", [
    ("(e12.4)", ["  0.1525E+02", " -0.2238E+02", "  0.0000E+00", "  0.1000-199", "         NaN"],
     ["  0.1525E+2 ", "  0.1525E+", "   0.1525E+2", "  0.0152E+04", "   0.0000E+0", "  0.1525X+02", "   .1525E+02"]),
    ("(es12.3)", ["   1.525E+01", "   0.000E+00"], ["  12.525E+01", "   0.525E+01"]),
    ("(f5.3)", ["-.500", "0.500"], [" .500", "*****", "0.50 "]),
    ("(1x,f5.3,'|')", [" 0.500|"], [" 0.500 ", "x0.500|", " 0.500"]),
    ("(1p,e12.4)", [], ["  1.5250E+01"]), ("(g12.4)", [], ["   15.25    "]), ("(f0.2)", [], ["15.25"]),
])
def test_each_descriptor_has_its_own_shape(text, printed, wrong):
    # `printed` is gfortran 12.2 output, `0.1000-199` included.
    values = [Value(kind="real")]
    for line in printed:
        assert read_row(line, place(text, values), values)[1] is None, line
    for line in wrong:
        assert read_row(line, place(text, values), values)[1], line


# ------------------------------------------------- the release, end to end

@pytest.fixture(scope="module")
def release():
    return load_bundled_snapshot()


def test_the_bundled_facts_trace_denit(release):
    match, source = _source(trace_output_column(release, "hru_nb_day.txt", "denit"))
    assert match["status"] == "resolved" and match["position"] == 15
    assert source["item"] == "hnb_d%denit" and source["declared_unit"] == "kg N/ha"
    assert match["printed_unit"]["text"] == "kgha"
    assert source["declared_at"] == "output_landscape_module.f90:90"
    assert source["writes"][0]["at"] == "hru_output.f90:75"
    assert source["writes"][0]["format_at"] == "hru_output.f90:342"
    match, source = _source(trace_output_column(release, "hru_nb_day.csv", "denit"))
    assert source["checks"]["characters"] == "delimited" and source["item"] == "hnb_d%denit"


def test_the_bundled_facts_keep_repeated_labels_apart(release):
    answer = trace_output_column(release, "basin_sd_chamorph_aa.txt", "deg_btm")
    assert answer["status"] == "ambiguous"
    assert [(m["position"], m["sources"][0]["item"], m["printed_unit"]["text"]) for m in answer["matches"]] == [
        (17, "bchsd_a%deg_btm", "tons"), (23, "bchsd_a%deg_btm_m", "m")]


def test_the_bundled_facts_leave_run_time_widths_unresolved(release):
    answer = trace_output_column(release, "reservoir_salt_day.csv", "so4_in")
    assert answer["status"] == "unresolved" and "run time" in answer["reason"]


def test_the_bundled_facts_find_a_label_over_the_wrong_item(release):
    _, source = _source(trace_output_column(release, "aquifer_day.txt", "orgn"))
    assert (source["status"], source["item"], source["label_names"]["item"]) == (
        "label_conflict", "aqu_d%cbn", "aqu_d%orgn")
    # `orgp` is printed over `orgn`; no item here is named orgp, so this is only noted.
    _, source = _source(trace_output_column(release, "aquifer_day.txt", "orgp"))
    assert source["item"] == "aqu_d%orgn" and "different names" in source["notes"][-1]


def test_a_unit_opened_as_two_files_is_left_unresolved(release):
    for file in ("channel_sd_subday.csv", "sd_chanbud_yr.csv"):
        answer = trace_output_column(release, file, "jday")
        assert answer["status"] == "unresolved" and "unit 4814" in answer["reason"]


def test_listing_a_file_and_refusing_a_log(release):
    answer = list_output_columns(release, "hru_nb_day.txt")
    table, = answer["tables"]
    assert len(table["columns"]) == 28 and {row["status"] for row in table["columns"]} == {"resolved"}
    log = list_output_columns(release, "files_out.out")
    assert log["status"] == "unresolved" and not log["tables"]


@pytest.mark.parametrize("compact", [False, True])
def test_the_tool_answers_in_json(release, compact):
    def call(**arguments):
        return handle(release, {"id": 1, "method": "tools/call", "params": {
            "name": "output_column", "arguments": arguments}}, compact)
    answer = json.loads(call(file="hru_nb_day.txt", column="denit")["result"]["content"][0]["text"])
    assert answer["matches"][0]["sources"][0]["item"] == "hnb_d%denit"
    assert answer["provenance"]["source_fingerprint"] == release.provenance.source_fingerprint
    assert "error" in call(file="hru_nb_day.txt", position=0)
    # It may open a file, so it stays out of the source-only batch.
    assert "output_column" not in BATCH_SOURCE_TOOLS


def test_python_the_tool_and_the_command_line_measure_alike(release, tmp_path, capsys):
    path = _file(tmp_path, "jday", "x")
    asked = {"file": "hru_nb_day.csv", "column": "denit", "check": str(path)}
    result = handle(release, {"id": 1, "method": "tools/call", "params": {"name": "output_column", "arguments": asked}},
                    False)
    from_tool = json.loads(result["result"]["content"][0]["text"])["measured"]
    assert main([asked["file"], "--column", "denit", "--check", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["measured"] == from_tool
    assert output_column(release, asked["file"], "denit", check=path)["measured"] == from_tool


def test_the_command_line(tmp_path, capsys):
    assert main(["hru_nb_day.txt", "--column", "denit"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "resolved"
    out = tmp_path / "deep" / "answer.json"
    assert main(["basin_sd_chamorph_aa.txt", "--column", "deg_btm", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["status"] == "ambiguous"
    assert main(["hru_nb_day.txt", "--column", "nope"]) == 1
    with pytest.raises(SystemExit):
        main(["hru_nb_day.txt", "--position", "0"])
