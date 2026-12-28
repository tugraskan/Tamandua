"""Tests for the read-only MCP server.

Every byte a tool returns lands in a model's context, so its output must be as
tight as the rendered index's. These guard the two ways a compact row can
quietly cost more than it should -- a sequence rendered as a Python repr, and
a column silently dropped when later rows introduce keys the first row lacked.
"""

from __future__ import annotations

import json
from pathlib import Path

from tamandua import __version__
from tamandua.mcp import server as _server_module

from tamandua.mcp.server import (
    BATCH_MAX_CALLS,
    BATCH_MAX_ITEM_BYTES,
    INVALID_PARAMS,
    Current,
    accepted_arguments,
    auto_source,
    handle,
    load_bundled_snapshot,
    render_compact,
    t_describe_type,
    t_file_io,
    t_find_procedure,
    t_loops,
    t_module_variable,
    t_writers,
    tool_specs,
)
from tamandua.index import (
    DerivedType,
    Field,
    IOUse,
    IndexError_,
    Loop,
    ModuleVariable,
    Procedure,
    Provenance,
    ScannerWarning,
    SelectCase,
    SourceIndex,
    Use,
    VariableDeclaration,
    WriterStatement,
)


def test_sequences_are_joined_not_repred() -> None:
    """`str(("a","b"))` emits a Python tuple, quotes and all -- noise the
    caller pays for on every row."""
    rows = [{"procedure": "aquifer_output", "fields": ("time%day", "iaq")}]
    text = render_compact(rows)
    assert "time%day,iaq" in text
    assert "(" not in text and "'" not in text


def test_unit_carries_its_name() -> None:
    """Unit and line are otherwise two bare numbers in adjacent columns. That
    exact ambiguity cost eight tool calls when the rendered index had it."""
    rows = [{"file": "aquifer_day.txt", "unit": "2520", "line": 22}]
    assert "unit=2520" in render_compact(rows)


def test_absent_unit_is_not_labelled() -> None:
    assert "unit=" not in render_compact([{"file": "x", "unit": None, "line": 1}])


def test_compact_row_has_a_header() -> None:
    """A tool result arrives without the schema, so the keys ride along."""
    text = render_compact([{"a": 1, "b": 2}, {"a": 3, "b": 4}])
    assert text.splitlines()[0] == "a|b"


def test_every_tool_declares_a_schema() -> None:
    for spec in tool_specs():
        assert spec["name"] and spec["description"]
        assert spec["inputSchema"]["type"] == "object"


def test_notifications_get_no_response() -> None:
    """A JSON-RPC notification has no id and must not be answered."""
    assert handle(None, {"jsonrpc": "2.0", "method": "notifications/initialized"}, False) is None


def test_initialize_reports_the_protocol_version() -> None:
    reply = handle(None, {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, False)
    assert reply["result"]["protocolVersion"]
    assert reply["result"]["serverInfo"]["name"] == "swatplus-source"
    assert reply["result"]["serverInfo"]["version"] == __version__
    assert "file_io first" in reply["result"]["instructions"]


def test_bundled_snapshot_answers_the_archetype_question() -> None:
    rows = t_file_io(load_bundled_snapshot(), "aquifer.aqu")
    assert all("buffered" not in row for row in rows)
    assert any(row["procedure"] == "aqu_read" for row in rows)


def test_unknown_method_still_answers() -> None:
    """A client that asks for something unsupported must not hang."""
    reply = handle(None, {"jsonrpc": "2.0", "id": 9, "method": "resources/list"}, False)
    assert reply["id"] == 9
    assert "result" in reply


def test_tools_list_is_json_serialisable() -> None:
    json.dumps(tool_specs())


# ---------------------------------------------- self-describing results

def test_no_cell_is_ever_blank() -> None:
    """A blank cell reads as a broken response rather than an absent value.

    `find_procedure` emitted `...|module=` for a module-less procedure, which a
    real session reported as the tool having failed.
    """
    text = render_compact([{"name": "aqu_read", "module": None, "other": ""}])
    for cell in text.splitlines()[1].split("|"):
        assert cell, "empty cell in a compact row"
    assert "none" in text


def test_empty_sequence_says_none() -> None:
    assert "none" in render_compact([{"callers": []}])


def test_scalar_results_echo_the_question() -> None:
    """A bare word is unreadable without context.

    `callers` returned `command` -- correct, and a real session read it as an
    empty response and fell back to grep.
    """
    from tamandua.mcp.server import t_callers

    class _Index:
        operators = None  # as in facts from before they were indexed

        def procedure(self, name):
            return None

        def callers_of(self, name):
            return ["command"]

        def call_sites_of(self, name):
            return ["command.f90:31 (command)"]

    text = render_compact(t_callers(_Index(), "hru_control"))
    assert "procedure=hru_control" in text
    assert "callers=command" in text
    assert "call_sites=command.f90:31 (command)" in text


def test_new_tools_are_declared() -> None:
    """Four capabilities the index file does not expose and dataselector does
    not cover: words to identifier, a type's contents, how execution arrives,
    and a run's numbers."""
    names = {spec["name"] for spec in tool_specs()}
    assert {"search_fields", "describe_type", "call_path", "read_output"} <= names


def test_read_output_reports_a_bad_file_rather_than_raising() -> None:
    """A tool that throws leaves the client with nothing to act on."""
    from tamandua.mcp.server import t_read_output

    class _Index:
        class provenance:
            source_path = "/nonexistent/src"

    result = t_read_output(_Index(), file="absent.txt", column="x")
    assert "error" in result


def test_rows_with_different_keys_keep_every_column() -> None:
    """Taking the header from the first row drops columns later rows add.

    `breakpoint` returns a condition only for stops inside a loop, and those
    conditions vanished entirely until the header became a union.
    """
    text = render_compact([{"a": 1}, {"a": 2, "b": 3}])
    assert text.splitlines()[0] == "a|b"
    assert text.splitlines()[1].endswith("|none")
    assert text.splitlines()[2] == "2|3"


def test_debugging_tools_are_declared() -> None:
    names = {spec["name"] for spec in tool_specs()}
    assert {"breakpoint", "scope_at"} <= names


def test_existing_tools_surface_the_widened_procedure_and_loop_facts() -> None:
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit=None, source_describe=None,
        source_fingerprint="abc", generated_at="2026-08-28T00:00:00Z",
        format_version="2", parser_commit=None,
    ))
    index.procedures["dispatch"] = Procedure(
        name="dispatch", module="routing", location="routing.f90:10-30",
        path="routing.f90",
        uses=[Use(module="state", only=("water",), line=11)],
        arguments=[VariableDeclaration(
            name="frac", declaration="real :: frac", line=12,
            vartype="real", initial=None, units="-", description="fraction",
        )],
        locals=[],
        select_cases=[SelectCase(subject="mode", cases=("1", "default"), line=15)],
    )
    index.loops["dispatch"] = [Loop(
        procedure="dispatch", line=20, end_line=24, index="i", header="do i = 1, n",
    )]

    procedure = t_find_procedure(index, "dispatch")
    assert procedure["uses"][0]["only"] == ("water",)
    assert procedure["arguments"][0]["line"] == 12
    assert procedure["select_cases"][0]["cases"] == ("1", "default")
    assert t_loops(index, "dispatch")[0]["end_line"] == 24


def test_writers_returns_the_complete_sidecar_expression() -> None:
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit=None, source_describe=None,
        source_fingerprint="abc", generated_at="2026-08-28T00:00:00Z",
        format_version="2", parser_commit=None,
    ))
    index.writers["state%water"] = ["route:18"]
    index.writer_statements["state%water"] = [WriterStatement(
        procedure="route", line=18,
        raw="state(i)%water = inflow + recharge",
    )]
    assert t_writers(index, "state%water")["assignments"] == [{
        "at": "route:18", "expression": "state(i)%water = inflow + recharge",
    }]


def test_scope_at_rejects_a_non_numeric_line() -> None:
    from tamandua.mcp.server import t_scope_at

    class _Index:
        def procedure(self, name):
            class _P:
                class location:
                    path = "x.f90"
            return _P()

    assert "error" in t_scope_at(_Index(), procedure="hru_control", line="abc")


def test_relevant_scanner_warning_rides_with_tool_answer() -> None:
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit=None, source_describe=None,
        source_fingerprint="abc", generated_at="2026-08-28T00:00:00Z",
        format_version="2", parser_commit=None,
    ))
    index.procedures["broken"] = Procedure(
        name="broken", module=None, location="broken.f90:1-4", path="broken.f90",
    )
    index.scanner_warnings.append(ScannerWarning(
        code="unclosed_block", message="if opened here is not closed",
        file="broken.f90", line=2, procedure="broken",
    ))

    reply = handle(index, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "find_procedure", "arguments": {"name": "broken"}},
    }, False)

    content = reply["result"]["content"]
    assert len(content) == 2
    assert "unclosed_block" in content[1]["text"]
    assert "broken.f90:2" in content[1]["text"]


def test_healthy_answer_does_not_pay_for_empty_warning_block() -> None:
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit=None, source_describe=None,
        source_fingerprint="abc", generated_at="2026-08-28T00:00:00Z",
        format_version="2", parser_commit=None,
    ))
    index.procedures["healthy"] = Procedure(
        name="healthy", module=None, location="healthy.f90:1-2", path="healthy.f90",
    )
    reply = handle(index, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "find_procedure", "arguments": {"name": "healthy"}},
    }, False)
    assert len(reply["result"]["content"]) == 1


# ------------------------------------------- module-level variables


def _salt_index() -> SourceIndex:
    """An index carrying the real `hsaltb_d` collision."""
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit=None, source_describe=None,
        source_fingerprint="abc", generated_at="2026-09-15T00:00:00Z",
        format_version="3", parser_commit=None,
    ))
    for item in (
        ModuleVariable(
            name="hsaltb_d", module="salt_module", vartype="real",
            declaration="real, dimension(:) :: hsaltb_d", line=44,
            units="kg", description="salt balance by hru",
        ),
        ModuleVariable(
            name="hsaltb_d", module="output_ls_salt_module", vartype="real",
            declaration="real, dimension(:) :: hsaltb_d", line=61,
            units="kg", description="salt balance output",
        ),
        ModuleVariable(
            name="max_aqu", module="aquifer_module", vartype="integer",
            declaration="integer, parameter :: max_aqu = 1000", line=20,
            units=None, description=None, initial="1000", is_parameter=True,
        ),
    ):
        index.module_variables[(item.module.lower(), item.name.lower())] = item
    return index


def test_describe_type_surfaces_the_declaration() -> None:
    """A derived-type component's declaration, not just its bare type name.

    Without it, `soil_profile%phys` reported only `type
    (soil_physical_properties)`, with no way to tell a scalar from
    `dimension(:), allocatable` -- the exact distinction a caller needs
    before it can serialize, copy, or size the state.
    """
    index = SourceIndex(provenance=Provenance(
        source_path="/src/swatplus", source_commit="de210d6",
        source_describe="62.0.0", source_fingerprint="abc123",
        generated_at="2026-09-22T00:00:00Z", format_version="4",
        parser_commit="7a6e21e",
    ))
    index.types["soil_profile"] = DerivedType(
        name="soil_profile", module="soil_module",
        location="soil_module.f90:5",
        fields=[
            Field(type_name="soil_profile", name="phys",
                  vartype="type (soil_physical_properties)",
                  units=None, description=None,
                  location="soil_module.f90:9",
                  declaration="type (soil_physical_properties), "
                              "dimension(:), allocatable :: phys"),
        ],
    )
    answer = t_describe_type(index, "soil_profile")
    assert answer[0]["declaration"] == (
        "type (soil_physical_properties), dimension(:), allocatable :: phys")
    assert "allocatable" in answer[0]["declaration"]


def test_an_ambiguous_name_returns_every_candidate_not_a_winner() -> None:
    """The answer the nm-generated symbol map gets wrong.

    It keys on the bare name and resolves duplicates by sorting the mangled
    symbols, so the winner is whichever module name sorts first -- unrelated
    to the scope the question came from. A tool that picked one would repeat
    exactly that, silently.
    """
    answer = t_module_variable(_salt_index(), "hsaltb_d")
    assert answer["declared_in"] == ["output_ls_salt_module", "salt_module"]
    assert "ambiguous" in answer
    assert len(answer["candidates"]) == 2


def test_a_module_qualifies_an_ambiguous_name() -> None:
    answer = t_module_variable(_salt_index(), "hsaltb_d", "salt_module")
    assert answer["module"] == "salt_module"
    assert answer["declared_at"] == "salt_module:44"
    assert answer["units"] == "kg"


def test_module_variable_surfaces_the_declaration() -> None:
    """The full declaration string, not just what's derived from it.

    `type`, `units` and `parameter` are all derived from `declaration`, but
    the tool never handed back the string itself -- so a caller could not
    tell `dimension(:)` from a scalar any more directly than `describe_type`
    could before it carried the same field.
    """
    answer = t_module_variable(_salt_index(), "hsaltb_d", "salt_module")
    assert answer["declaration"] == "real, dimension(:) :: hsaltb_d"


def test_a_parameter_says_it_has_no_object_symbol() -> None:
    """Four SWAT+ declarations are compile-time constants. A caller building a
    debugger symbol map has to exclude them, so the answer says so."""
    answer = t_module_variable(_salt_index(), "max_aqu")
    assert "no object symbol" in answer["parameter"]
    assert answer["initial"] == "1000"


def test_an_unknown_name_falls_back_to_a_search() -> None:
    answer = t_module_variable(_salt_index(), "salt balance")
    assert answer["exact"] == "none"
    assert {row["module"] for row in answer["similar"]} == {
        "salt_module", "output_ls_salt_module"}
    assert t_module_variable(_salt_index(), "nothing_here")["found"] == "no"


def test_every_tool_spec_is_well_formed() -> None:
    """A malformed schema makes a tool unusable without failing loudly."""
    for spec in tool_specs():
        assert spec["name"] and spec["description"]
        schema = spec["inputSchema"]
        assert schema["type"] == "object"
        for required in schema.get("required", []):
            assert required in schema["properties"], (
                f"{spec['name']} requires {required}, which it does not declare")
# ------------------------------------------------- a bad call must not be fatal

def _bad_call_index() -> SourceIndex:
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit=None, source_describe=None,
        source_fingerprint="abc", generated_at="2026-08-28T00:00:00Z",
        format_version="2", parser_commit=None,
    ))
    index.procedures["aqu_read"] = Procedure(
        name="aqu_read", module=None, location="aqu_read.f90:1-67",
        path="aqu_read.f90",
    )
    return index


def _call(index, name, arguments, *, compact=True):
    return handle(index, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}},
                  compact=compact)


def test_a_wrong_argument_name_returns_an_error_instead_of_raising() -> None:
    """dispatch() splats caller arguments straight into the tool.

    One wrong keyword -- `query` where search_fields takes `text`, which a
    client guesses on its first try -- raised TypeError out through serve() and
    killed the process. The client saw its tools vanish mid-session, with no
    error and nothing in the transcript explaining it.
    """
    index = _bad_call_index()
    response = _call(index, "search_fields", {"query": "lateral flow"})

    assert "error" in response, "a bad argument name must not propagate"
    assert response["error"]["code"] == INVALID_PARAMS


def test_the_error_names_the_arguments_the_tool_accepts() -> None:
    """Naming the fix is what turns a dead session into a corrected retry."""
    index = _bad_call_index()
    message = _call(index, "search_fields", {"query": "x"})["error"]["message"]

    assert "query" in message
    assert "search_fields accepts: text" in message


def test_an_unknown_tool_is_an_error_not_an_exit() -> None:
    index = _bad_call_index()
    response = _call(index, "no_such_tool", {})

    assert response["error"]["code"] == INVALID_PARAMS
    assert "no_such_tool" in response["error"]["message"]


def test_the_server_still_answers_after_a_bad_call() -> None:
    """The point of the fix: one malformed call costs one call, not the session."""
    index = _bad_call_index()
    _call(index, "search_fields", {"query": "x"})

    good = _call(index, "find_procedure", {"name": "aqu_read"})
    assert "error" not in good
    assert "aqu_read" in good["result"]["content"][0]["text"]


def test_accepted_arguments_reads_the_published_schema() -> None:
    assert accepted_arguments("search_fields") == ["text"]
    assert accepted_arguments("find_procedure") == ["name", "summary"]
    assert accepted_arguments("file_io") == ["file", "summary"]
    assert accepted_arguments("nope") == []


def test_find_procedure_summary_keeps_location_counts_and_advisories() -> None:
    index = _bad_call_index()
    proc = index.procedure("aqu_read")
    proc.kind = "subroutine"
    proc.module = "aquifer"
    proc.uses.append(Use(module="state", only=("water",), line=2))
    proc.select_cases.append(SelectCase(subject="mode", cases=("1", "default"), line=20))
    index.scanner_warnings.append(ScannerWarning(
        code="example", message="Scanner advisory", file=proc.path, line=20, procedure=proc.name,
    ))
    full = t_find_procedure(index, "aqu_read")
    assert full == t_find_procedure(index, "aqu_read", summary=False)
    assert full["uses"][0]["only"] == ("water",)
    assert t_find_procedure(index, "missing", summary=True) == {"name": "missing", "found": "no"}
    summary = t_find_procedure(index, "AQU_READ", summary=True)
    assert summary == {
        "name": "aqu_read", "at": "aqu_read.f90:1-67", "kind": "subroutine", "module": "aquifer",
        "uses_count": 1, "arguments_count": 0, "locals_count": 0, "select_cases_count": 1,
        "details": "Set summary=false for the complete procedure details.",
    }
    for compact in (False, True):
        args = {"name": "aqu_read"}
        complete = _call(index, "find_procedure", args, compact=compact)["result"]["content"]
        concise = _call(index, "find_procedure", {**args, "summary": True},
                        compact=compact)["result"]["content"]
        assert concise[1] == complete[1]
        if compact:
            assert "uses_count=1" in concise[0]["text"] and "water" not in concise[0]["text"]
        else:
            assert json.loads(concise[0]["text"]) == summary


def test_file_io_summary_counts_all_sites_and_warns_about_omitted_procedures() -> None:
    index = _bad_call_index()
    index.procedures["hidden"] = Procedure(
        name="hidden", module=None, path="hidden.f90", location="hidden.f90:1-5",
    )
    index.scanner_warnings.append(ScannerWarning(
        code="omitted_reader", message="Scanner advisory", file="hidden.f90", line=2, procedure="hidden",
    ))
    file = "aquifer.aqu"
    uses = index.io_by_file[file]
    for procedure, lines in (("hidden", [2, 3]), ("c_reader", [7]), ("b_reader", [6]),
                             ("aqu_read", [12, 4, 8, 10])):
        uses.extend(IOUse(file, "read", "107", procedure, line, ("water",)) for line in lines)
    uses.append(IOUse(file, "write", "54", "aqu_write", 11, ("discharge",)))
    assert len(t_file_io(index, file)) == 9
    summary = t_file_io(index, file, summary=True)
    assert summary["total_sites"] == 9 and summary["omitted_sites"] == 3
    assert summary["operations"] == [
        {"op": "read", "total_sites": 8, "total_procedures": 4,
         "omitted_sites": 3, "omitted_procedures": 1},
        {"op": "write", "total_sites": 1, "total_procedures": 1,
         "omitted_sites": 0, "omitted_procedures": 0},
    ]
    assert summary["locations"][0] == {
        "op": "read", "procedure": "aqu_read", "lines": [4, 8, 10], "omitted_sites": 1,
    }
    assert len(summary["locations"]) == 4
    assert summary["locations"][-1]["lines"] == [11]
    empty = t_file_io(index, "missing", summary=True)
    assert empty["total_sites"] == empty["omitted_sites"] == 0
    assert empty["operations"] == empty["locations"] == t_file_io(index, "missing") == []
    for compact in (False, True):
        args = {"file": file}
        complete = _call(index, "file_io", args, compact=compact)["result"]["content"]
        explicit_full = _call(index, "file_io", {**args, "summary": False},
                              compact=compact)["result"]["content"]
        concise = _call(index, "file_io", {**args, "summary": True},
                        compact=compact)["result"]["content"]
        assert complete == explicit_full
        assert concise[1] == complete[1] and "omitted_reader" in concise[1]["text"]
        if compact:
            assert "read|aqu_read|4,8,10|1" in concise[0]["text"]
            assert "summary=false" in concise[0]["text"]
        else:
            assert json.loads(concise[0]["text"]) == summary


def test_batch_runs_five_callers_in_order_with_independent_errors() -> None:
    index = _bad_call_index()
    names = ["fifth", "first", "fourth", "second", "third"]
    for number, name in enumerate(names, start=1):
        index.procedures[name] = Procedure(name, None, f"{name}.f90:1-2", f"{name}.f90",
                                           called_by=[f"caller_{number}"])
    calls = [{"name": "callers", "arguments": {"procedure": name}} for name in names]
    calls.insert(2, {"name": "callers", "arguments": {"wrong_parameter": "first"}})
    calls.insert(4, {"name": "read_output", "arguments": {"file": "run.txt", "column": "q"}})
    calls.insert(6, {"name": "batch", "arguments": {"calls": []}})
    replies = []
    for compact in (True, False):
        content = _call(index, "batch", {"calls": calls}, compact=compact)["result"]["content"]
        assert len(content) == 1
        replies.append(json.loads(content[0]["text"]))
    assert replies[0] == replies[1]
    results = replies[0]["results"]
    assert [item["index"] for item in results] == list(range(8))
    successful = [item["result"] for item in results if "result" in item]
    assert [item["procedure"] for item in successful] == names
    assert [item["callers"] for item in successful] == [[f"caller_{i}"] for i in range(1, 6)]
    assert [item["error"]["code"] for item in results if "error" in item] == [
        "invalid_arguments", "tool_not_allowed", "tool_not_allowed",
    ]


def test_batch_keeps_summary_advisories_per_lookup() -> None:
    index = _bad_call_index()
    for name in ("a_reader", "b_reader", "c_reader", "z_reader"):
        file = f"{name}.f90"
        index.procedures[name] = Procedure(name, None, f"{file}:1-3", file)
        index.io_by_file["aquifer.aqu"].append(IOUse("aquifer.aqu", "read", "107", name, 2))
    index.scanner_warnings.append(ScannerWarning(
        code="z_advisory", message="Advisory for a reader omitted from the summary",
        file="z_reader.f90", line=2, procedure="z_reader",
    ))
    calls = [
        {"name": "find_procedure", "arguments": {"name": "z_reader", "summary": True}},
        {"name": "file_io", "arguments": {"file": "aquifer.aqu", "summary": True}},
        {"name": "find_procedure", "arguments": {"name": "aqu_read"}},
        {"name": "find_procedure", "arguments": {}},
    ]
    content = _call(index, "batch", {"calls": calls})["result"]["content"]
    assert len(content) == 1
    procedure, file_io, healthy, bad_call = json.loads(content[0]["text"])["results"]
    assert procedure["result"]["locals_count"] == 0
    assert file_io["result"]["omitted_sites"] == 1
    assert "z_reader" not in [row["procedure"] for row in file_io["result"]["locations"]]
    assert [procedure["scanner_warnings"][0]["code"], file_io["scanner_warnings"][0]["code"]] == [
        "z_advisory", "z_advisory",
    ]
    assert "scanner_warnings" not in healthy and "scanner_warnings" not in bad_call
    assert bad_call["error"]["code"] == "lookup_failed"


def test_batch_limits_work_inputs_and_response_bytes() -> None:
    index = _bad_call_index()
    proc = index.procedure("aqu_read")
    proc.locals.append(VariableDeclaration(
        "test", "x" * (BATCH_MAX_ITEM_BYTES - 500), 1, None, None, None, None,
    ))
    call = {"name": "find_procedure", "arguments": {"name": "aqu_read"}}
    reply = _call(index, "batch", {"calls": [call] * (BATCH_MAX_CALLS + 1)})
    assert reply["error"]["code"] == INVALID_PARAMS
    content = _call(index, "batch", {"calls": [call] * BATCH_MAX_CALLS})["result"]["content"]
    text = content[0]["text"]
    assert len(text.encode("utf-8")) < 64 * 1024
    assert all("result" in item for item in json.loads(text)["results"])

    proc.locals[0].declaration = "水" * 1_500  # exceeds the limit after JSON escaping
    calls = [call, {"name": "find_procedure", "arguments": {"name": "x" * 257}},
             "callers", {"name": "provenance"}]
    content = _call(index, "batch", {"calls": calls})["result"]["content"]
    large, bad_args, malformed, last = json.loads(content[0]["text"])["results"]
    assert large["error"]["code"] == "response_too_large"
    assert large["error"]["max_bytes"] == BATCH_MAX_ITEM_BYTES
    assert "summary=true" in large["error"]["message"]
    assert bad_args["error"]["code"] == "invalid_arguments"
    assert malformed["error"]["code"] == "invalid_call"
    assert last["result"]["format_version"] == "2"


# ------------------------------------------- which tree is this server reading

def _index_at(path: str, commit: str | None, describe: str | None = None) -> SourceIndex:
    return SourceIndex(provenance=Provenance(
        source_path=path, source_commit=commit, source_describe=describe,
        source_fingerprint="abc", generated_at="2026-09-16T00:00:00Z",
        format_version="3", parser_commit=None,
    ))


def test_live_source_note_names_the_tree_and_commit() -> None:
    """The one fact a caller needs before quoting a file and line.

    A server aimed at the wrong checkout answers confidently, correctly, and
    about code the caller is not looking at. Nothing in a tool result gives
    that away, so it has to be said up front.
    """
    note = Current(_index_at("/repo/src", "de210d64db4f1d75"), source=Path("/repo/src")).source_note

    assert "/repo/src" in note
    assert "de210d64db4f" in note


def test_bundled_source_note_does_not_read_as_a_working_tree() -> None:
    """Its provenance path names the build machine, which invites the mistake."""
    note = Current(_index_at("/someone/elses/machine/src", "de210d6", "62.0.0")).source_note

    assert "bundled" in note
    assert "62.0.0" in note
    assert "working tree" in note


def test_a_fallback_says_why_it_fell_back() -> None:
    """Silently serving the bundle is the failure this whole change is about."""
    note = Current(
        _index_at("/x", "abc", "62.0.0"),
        fallback_reason="The working directory /repo is a SWAT+ checkout, but "
                        "it could not be indexed (no parser).",
    ).source_note

    assert "could not be indexed" in note
    assert "/repo" in note


def test_initialize_carries_the_source_note() -> None:
    """Sent once per session, so the warning is free at the scale that matters."""
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}

    result = handle(_index_at("/repo/src", "abc"), request, True,
                    "Source: /repo/src at commit abc")["result"]

    assert "Source: /repo/src at commit abc" in result["instructions"]
    # the standing guidance survives alongside it
    assert "facts-only tools" in result["instructions"]


def test_initialize_without_a_note_is_unchanged() -> None:
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}

    result = handle(_index_at("/repo/src", "abc"), request, True)["result"]

    assert "Source:" not in result["instructions"]


# ------------------------------------------------- choosing without a config

def test_auto_source_reads_the_working_directory_when_it_is_a_checkout(
    tmp_path, monkeypatch
) -> None:
    """An editor starts the server inside the project it has open."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "demo.f90").write_text("      subroutine demo\n      end subroutine demo\n")
    monkeypatch.chdir(tmp_path)
    built = _index_at(str(src), "abc")
    monkeypatch.setattr(_server_module, "build_source_index", lambda *a, **k: built)

    current = auto_source()

    assert str(src) in current.source_note
    assert "bundled" not in current.source_note


def test_auto_source_uses_the_bundle_when_there_is_no_project(
    tmp_path, monkeypatch
) -> None:
    """A desktop chat app has no project and starts somewhere neutral."""
    monkeypatch.chdir(tmp_path)

    assert "bundled" in auto_source().source_note


def test_auto_source_falls_back_loudly_when_the_tree_cannot_be_indexed(
    tmp_path, monkeypatch
) -> None:
    """Better the bundled release than a dead server -- but say so."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "demo.f90").write_text("      subroutine demo\n      end subroutine demo\n")
    monkeypatch.chdir(tmp_path)

    def refuse(*_a, **_k):
        raise IndexError_("cannot find swatplus-reference-corpus")

    monkeypatch.setattr(_server_module, "build_source_index", refuse)

    note = auto_source().source_note
    assert "bundled" in note
    assert "could not be indexed" in note
    assert "cannot find swatplus-reference-corpus" in note


def test_pinning_only_the_parser_still_auto_detects_the_source(
    tmp_path, monkeypatch
) -> None:
    """--corpus names the parser to build with, never the tree to read.

    It was in the condition that selects the explicit-source path, so the one
    config this feature exists for -- pin the parser once, because it is the
    same for every project, and let the source follow whatever is open --
    silently skipped auto-detection and lost the bundled fallback with it.
    """
    monkeypatch.chdir(tmp_path)  # not a checkout, so the bundle should answer

    current = auto_source(Path("/some/parser"))

    assert "bundled" in current.source_note


def test_the_parser_pin_reaches_the_build(tmp_path, monkeypatch) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "demo.f90").write_text("      subroutine demo\n      end subroutine demo\n")
    monkeypatch.chdir(tmp_path)
    seen: dict = {}

    def record(source, corpus):
        seen["corpus"] = corpus
        return _index_at(str(src), "abc")

    monkeypatch.setattr(_server_module, "build_source_index", record)

    auto_source(Path("/some/parser"))

    assert seen["corpus"] == Path("/some/parser")
