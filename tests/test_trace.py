from dataclasses import replace
import json

from tamandua.index import (
    Copy, DerivedType, Field, IOUse, ModuleVariable, Procedure, Provenance, Read,
    SourceIndex, WriterStatement,
)
from tamandua.index.context import procedure_context
from tamandua.index.reads import logical_statement_spans
from tamandua.index.trace import trace_variable
from tamandua.mcp.server import handle


def _index() -> SourceIndex:
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit=None, source_describe=None, source_fingerprint="test",
        generated_at="2026-12-17T00:00:00Z", format_version="8", parser_commit=None,
    ))
    index.module_variables["basin_module", "pco"] = ModuleVariable(
        "pco", "basin_module", "type (basin_print_codes)", "type (basin_print_codes) :: pco",
        271, None, None,
    )
    index.types["basin_print_codes"] = DerivedType(
        "basin_print_codes", "basin_module", "basin_module.f90:160", [
            Field("basin_print_codes", "int_day_cur", "integer", None, "current day since last print",
                  "basin_module.f90:164", "integer :: int_day = 7, int_day_cur = 1"),
        ],
    )
    source = """\
subroutine time_control
  if (print_enabled) then
    pco%int_day_cur = pco%int_day_cur + 1
    if (pco%int_day_cur > pco%int_day) pco%int_day_cur = 1
  end if
end subroutine time_control
"""
    for name in ("time_control", "basin_print_codes_read", "calsoft_control", "hru_output"):
        index.procedures[name] = Procedure(name, None, f"{name}.f90:1-800", f"{name}.f90")
    index.contexts["time_control"] = procedure_context(1, 6, logical_statement_spans(source))
    for target, procedure, line, expression in (
        ("pco%int_day_cur", "time_control", 3, "pco%int_day_cur = pco%int_day_cur + 1"),
        ("pco%int_day_cur", "time_control", 4, "if (pco%int_day_cur > pco%int_day) pco%int_day_cur = 1"),
        ("pco%int_day_cur", "basin_print_codes_read", 790, "pco%int_day_cur = pco%int_day"),
        ("pco", "calsoft_control", 28, "pco = pco_init"),
        ("other%int_day_cur", "calsoft_control", 39, "other%int_day_cur = 8"),
    ):
        index.writers[target].append(f"{procedure}:{line}")
        index.writer_statements[target].append(WriterStatement(procedure, line, expression))
    index.copies["pco%int_day_cur"].append(Copy(
        "basin_print_codes_read", 790, "pco%int_day_cur", "=", "pco%int_day",
    ))
    index.io_by_file["print.prt"].append(IOUse(
        "print.prt", "read", "107", "basin_print_codes_read", 28, ("pco%int_day",),
    ))
    index.reads["pco%int_day_cur"].extend([
        Read("time_control", 3, "assignment", "pco%int_day_cur"),
        Read("time_control", 4, "condition", "if"),
    ])
    index.reads["other%int_day_cur"].append(Read("calsoft_control", 39, "output", "other.txt"))
    index.reads["hnb_d"].extend([
        Read("hru_output", 73, "output", "hru_nb_day.txt"),
        Read("hru_output", 76, "output", "hru_nb_day.csv"),
    ])
    index.reads["hnb_d%denit"].append(Read("hru_output", 101, "output", "example.txt"))
    index.read_statements.update({
        "time_control:3": source.splitlines()[2].strip(),
        "hru_output:73": "write (2020,104) hnb_d(j)",
    })
    return index


def test_trace_reports_initializers_guarded_writes_and_possible_copy_inputs():
    result = trace_variable(_index(), "PCO%INT_DAY_CUR")
    assert result["path"] == "pco%int_day_cur"
    declaration, = result["declarations"]
    assert declaration["at"] == "basin_module.f90:164" and declaration["initializer"] == "1"
    assert declaration["via"][0]["at"] == "basin_module:271"
    assert result["inputs"] == []
    copy, = result["possible_copy_inputs"]
    assert copy["target"] == "pco%int_day" and copy["file"] == "print.prt"
    assert copy["at"] == "basin_print_codes_read.f90:28"
    assert copy["via"]["at"] == "basin_print_codes_read.f90:790"
    assert [item["line"] for item in result["writes"]] == [790, 3, 4]
    reset = result["writes"][-1]
    assert reset["expression"] == "if (pco%int_day_cur > pco%int_day) pco%int_day_cur = 1"
    assert [(item["kind"], item["line"]) for item in reset["context"]] == [("if", 2), ("logical if", 4)]
    possible, = result["possible_record_writes"]
    assert possible["match"] == "possible_record" and possible["expression"] == "pco = pco_init"
    assert result["outputs"] == []  # other%int_day_cur is an unrelated component


def test_trace_keeps_whole_record_outputs_separate_and_pages_in_both_modes():
    index = _index()
    result = trace_variable(index, "hnb_d(j)%denit")
    assert result["outputs"][0]["detail"] == "example.txt"
    assert [row["detail"] for row in result["possible_record_outputs"]] == ["hru_nb_day.txt", "hru_nb_day.csv"]
    assert result["possible_record_outputs"][0]["statement"] == "write (2020,104) hnb_d(j)"
    page = trace_variable(index, "hnb_d%denit", section="possible_record_outputs", limit=1)
    assert page["counts"]["possible_record_outputs"] == {"total": 2, "shown": 1, "omitted": 1, "next_offset": 1}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "trace_variable", "arguments": {
            "variable": "hnb_d%denit", "section": "possible_record_outputs", "offset": 1, "limit": 1,
        },
    }}
    for compact in (True, False):
        reply = handle(index, request, compact)
        following = json.loads(reply["result"]["content"][0]["text"])
        assert following["possible_record_outputs"][0]["line"] == 76
        assert "next_offset" not in following["counts"]["possible_record_outputs"]


def test_trace_handles_legacy_facts_without_filling_missing_evidence():
    index = _index()
    index.provenance = replace(index.provenance, format_version="5")
    index.reads_indexed = False
    index.contexts.clear()
    index.writer_statements.clear()
    result = trace_variable(index, "pco%int_day_cur", limit=1)
    assert any("older facts omit logical IF assignments" in note for note in result["notes"])
    assert any("Uses and outputs require an RHS sidecar" in note for note in result["notes"])
    assert result["uses"] == []
    assert result["writes"][0]["expression"] == "unavailable"
    assert result["writes"][0]["context_status"] == "not_indexed"
