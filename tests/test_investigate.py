"""The opt-in investigate_source tool: routing, citations, limits and an unchanged default."""

from dataclasses import replace
import io
import json
import re

import pytest

from tamandua.index import (
    Copy, DerivedType, Field, IOUse, ModuleVariable, OperatorFacts, OperatorUse, Procedure, Provenance, Read, ScannerWarning,
    SourceIndex, VariableDeclaration, WriterStatement,
)
from tamandua.index.context import procedure_context
from tamandua.index.investigate import MAX_BYTES, MAX_LIMIT, MAX_QUESTION_CHARS, investigate_source
from tamandua.index.reads import logical_statement_spans
from tamandua.index.trace import variable_evidence
from tamandua.mcp import server
from tamandua.mcp.server import INVALID_PARAMS, TOOLS, handle, tool_specs

CONTROL = """\
subroutine land_control
  do j = 1, n
    if (mode == 1) then
      call soil_step (j)
      pool%water = pool%water + rain
    else
      call soil_step (0)
    end if
  end do
end subroutine land_control
"""


def _declared(name, line=2, text="real"):
    return VariableDeclaration(name, f"{text} :: {name}", line, text, None, None, None)


def _index() -> SourceIndex:
    index = SourceIndex(provenance=Provenance(
        source_path="/src", source_commit="0123456789abcdef", source_describe=None, source_fingerprint="f" * 32,
        generated_at="2026-12-24T00:00:00Z", format_version="12", parser_commit=None))
    index.operators = OperatorFacts()
    for name in ("main", "command", "land_control", "soil_step", "pool_read", "pool_output", "salt_balance"):
        index.procedures[name] = Procedure(name, None, f"{name}.f90:1-900", f"{name}.f90", kind="subroutine")

    def call(caller, line, callee, text=None):
        index.procedures[callee].called_by.append(caller)
        index.procedures[callee].called_at.append(f"{caller}:{line}")
        index.procedures[caller].callees.append(callee)
        if text:
            index.read_statements[f"{caller}:{line}"] = text

    call("main", 9, "command")
    call("command", 40, "land_control")
    call("land_control", 4, "soil_step", "call soil_step (j)")
    call("land_control", 7, "soil_step", "call soil_step (0)")
    index.call_paths["soil_step"] = [["main", "command", "land_control", "soil_step"]]
    index.contexts["land_control"] = procedure_context(1, 10, logical_statement_spans(CONTROL))

    index.types["pool_type"] = DerivedType("pool_type", "pool_module", "pool_module.f90:3", [
        Field("pool_type", "water", "real", "mm", "stored water", "pool_module.f90:4", "real :: water = 0."),
        Field("pool_type", "depth", "real", None, None, "pool_module.f90:5", "real :: depth"),
    ])
    index.types["salt_balance"] = DerivedType("salt_balance", "pool_module", "pool_module.f90:30")
    for name in ("pool", "pool_day"):
        index.module_variables["pool_module", name] = ModuleVariable(
            name, "pool_module", "type (pool_type)", f"type (pool_type) :: {name}", 12, None, None)
    for module in ("salt_module", "output_module"):
        index.module_variables[module, "salt_d"] = ModuleVariable(
            "salt_d", module, "real", "real :: salt_d", 44, None, None)
    for path, procedure, line, text in (
        ("pool%water", "land_control", 5, "pool%water = pool%water + rain"),
        ("pool%water", "soil_step", 20, "pool%water = 0."),
        ("pool", "command", 11, "pool = pool_zero"),
        ("pool_day%depth", "command", 12, "pool_day%depth = 1."),
        ("pool%depth", "command", 13, "pool%depth = 2."),
        ("salt_d", "soil_step", 21, "salt_d = 1."),
    ):
        index.writers[path].append(f"{procedure}:{line}")
        index.writer_statements[path].append(WriterStatement(procedure, line, text))
        index.read_statements[f"{procedure}:{line}"] = text
    index.reads["pool%water"].append(Read("land_control", 5, "assignment", "pool%water"))
    for use in (
        IOUse("pool.ini", "open", "107", "pool_read", 8),
        IOUse("pool.ini", "read", "107", "pool_read", 9, ("pool%depth",)),
        IOUse("pool_day.txt", "write", "2000", "pool_output", 15, ("pool",)),
    ):
        index.io_by_file[use.file].append(use)
        index.io_by_unit[use.unit].append(use)
    return index


def _fan_out(index: SourceIndex, count=700) -> SourceIndex:
    for number in range(count):
        name = f"caller_{number:03d}"
        index.procedures[name] = Procedure(name, None, f"{name}.f90:1-90", f"{name}.f90", callees=["soil_step"])
        index.procedures["soil_step"].called_by.append(name)
        index.procedures["soil_step"].called_at.append(f"{name}:7")
        index.read_statements[f"{name}:7"] = f"call soil_step ({number}, " + "long_argument_name, " * 40 + ")"
        index.writers["pool%water"].append(f"{name}:8")
        index.reads["pool%water"].append(Read(name, 9, "condition", "if"))
        index.read_statements[f"{name}:9"] = "if (pool%water > 0.) then"
    return index


def _ask(index, *, on=True, compact=False, **arguments):
    return handle(index, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "investigate_source", "arguments": arguments}},
                  compact, investigate=on)


def _sites(payload, section, position=0):
    rows = payload["results"][position]["evidence"].get(section, [])
    return [site["at"] for group in rows for site in group.get("sites", [group])]


# ---------------------------------------------------------------- activation

def test_the_default_server_does_not_offer_or_run_the_tool() -> None:
    names = [spec["name"] for spec in tool_specs()]
    assert names == [name for name, *_ in TOOLS] and len(names) == 21
    assert "investigate_source" not in names
    listed = handle(None, {"id": 1, "method": "tools/list"}, True)["result"]["tools"]
    assert listed == tool_specs()
    started = handle(None, {"id": 1, "method": "initialize"}, True)["result"]["instructions"]
    assert "investigate" not in started and "call file_io first" in started
    refused = _ask(_index(), on=False, question="What calls soil_step?")
    assert refused["error"] == {"code": INVALID_PARAMS, "message": "ValueError: unknown tool: investigate_source"}


def test_the_flag_adds_one_tool_first_and_leaves_the_rest_alone() -> None:
    listed = handle(None, {"id": 1, "method": "tools/list"}, True, None, True)["result"]["tools"]
    assert listed[0]["name"] == "investigate_source" and listed[1:] == tool_specs()
    started = handle(None, {"id": 1, "method": "initialize"}, True, "Source: here.", True)["result"]["instructions"]
    assert "investigate_source" in started and started.endswith("Source: here.")
    request = {"id": 2, "method": "tools/call", "params": {"name": "callers", "arguments": {"procedure": "soil_step"}}}
    for compact in (False, True):
        assert handle(_index(), request, compact) == handle(_index(), request, compact, None, True)


def test_the_flag_reaches_the_running_server(monkeypatch) -> None:
    lines = [{"id": 1, "method": "tools/list"}, {"id": 2, "method": "tools/call", "params": {
        "name": "investigate_source", "arguments": {"target": "soil_step", "task": "procedure"}}}]
    monkeypatch.setattr(server, "auto_source", lambda corpus: server.Current(_index()))
    real = server.serve
    for flags, count in ((["--compact"], 21), (["--compact", "--investigate"], 22)):
        out = io.StringIO()
        monkeypatch.setattr(server, "serve", lambda current, **options: real(
            current, io.StringIO("\n".join(map(json.dumps, lines))), out, **options))
        assert server.main(flags) == 0
        listed, called = map(json.loads, out.getvalue().splitlines())
        assert len(listed["result"]["tools"]) == count
        assert ("result" in called) == (count == 22)


def test_compact_mode_keeps_this_tool_structured() -> None:
    texts = [_ask(_index(), compact=compact, question="What calls soil_step?")["result"]["content"]
             for compact in (True, False)]
    assert texts[0] == texts[1] and len(texts[0]) == 1
    assert json.loads(texts[0][0]["text"])["status"] == "found"


# ------------------------------------------------------------------- routing

@pytest.mark.parametrize("question, target, task, sections", [
    ("Where is pool%water set?", "pool%water", "variable", {"declarations", "writes"}),
    ("Where is pool(j)%water updated?", "pool%water", "variable", {"declarations", "writes"}),
    ("What calls soil_step?", "soil_step", "procedure", {"callers"}),
    ("Where is soil_step called?", "soil_step", "procedure", {"callers"}),
    ("What does land_control call?", "land_control", "procedure", {"callees"}),
    ("What is called by land_control?", "land_control", "procedure", {"callees"}),
    ("What calls command?", "command", "procedure", {"callers"}),
    ("Which routine reads pool.ini?", "pool.ini", "file", {"reads"}),
])
def test_common_questions_reach_the_matching_sections(question, target, task, sections) -> None:
    payload = investigate_source(_index(), question)
    result = payload["results"][0]
    assert (payload["status"], result["target"], result["task"]) == ("found", target, task)
    assert set(result["evidence"]) == sections
    assert result["matched_by"]


def test_a_relationship_question_keeps_its_direction() -> None:
    for question in ("Does land_control call soil_step?", "Is soil_step called from land_control?"):
        result = investigate_source(_index(), question)["results"][0]
        assert (result["target"], result["within"]) == ("soil_step", "land_control")
        assert result["counts"]["callers"]["total"] == 2
    payload = investigate_source(_index(), "Does pool_read call soil_step?")
    assert payload["status"] == "no_evidence"
    missing = payload["results"][0]
    assert missing["none_indexed"] == ["callers", "paths"] and missing["evidence"] == {}
    assert "No direct call from pool_read to soil_step is indexed." in missing["notes"]


def test_a_named_routine_limits_a_variable_and_says_so() -> None:
    result = investigate_source(_index(), "How is pool%water used in land_control?")["results"][0]
    assert result["within"] == "land_control" and result["rows_outside_within"] == 2
    assert result["counts"]["uses"] == {"total": 1, "shown": 1}


@pytest.mark.parametrize("question", [
    "Where is pool%water used outside land_control?",
    "Where is pool%water used outside of the subroutine land_control?",
    "Which routines other than land_control use pool%water?",
    "Which other routines than land_control use pool%water?",
    "Except for `land_control`, where is pool%water used?",
    "Where is pool%water used, but not in land_control?",
    "Where is pool%water used apart from in land_control?",
    "Is pool%water used by anything but land_control?",
    "Where is pool%water used (land_control excluded)?",
])
def test_an_excluded_routine_never_becomes_the_scope(question) -> None:
    payload = investigate_source(_index(), question)
    result, = payload["results"]
    assert payload["status"] == "partial" and "within" not in result
    assert result["target"] == "pool%water" and "limited to" not in result["matched_by"]
    assert [(row["name"], row["reason"]) for row in payload["unresolved"]] == [("land_control", "unsupported")]


def test_exclusion_keeps_every_other_site() -> None:
    writes = _sites(investigate_source(_index(), "Where is pool%water set outside land_control?"), "writes")
    assert writes == ["land_control.f90:5", "soil_step.f90:20"]


@pytest.mark.parametrize("question", [
    "Where is pool%water used inside land_control?",
    "How is pool%water used within the land_control routine?",
    "Where does land_control use pool%water?",
    "Why is pool%water not used in land_control?",
    "Where is pool%water used but not set in land_control?",
    "Is pool%water used outside the loop in land_control?",
    "Where is pool%water used in land_control but not in soil_step?",
    "Is pool%water used not in soil_step but in land_control?",
])
def test_a_positive_scope_still_limits(question) -> None:
    payload = investigate_source(_index(), question)
    assert "unresolved" not in payload
    assert [row["within"] for row in payload["results"]] == ["land_control"]


def test_exclusion_applies_to_lists_calls_variables_and_ordinary_names() -> None:
    def ask(question):
        payload = investigate_source(_index(), question)
        return ([(row["target"], row.get("within")) for row in payload.get("results", [])],
                {row["name"] for row in payload.get("unresolved", [])})

    both = {"land_control", "soil_step"}
    assert ask("Where is pool%water used outside land_control and soil_step?") == ([("pool%water", None)], both)
    assert ask("Where is pool%water used, not in land_control or in soil_step?") == ([("pool%water", None)], both)
    assert ask("Outside soil_step, land_control sets pool%water where?") == ([("pool%water", "land_control")], set())
    assert ask("What does land_control call other than soil_step?") == ([("land_control", None)], {"soil_step"})
    assert ask("Which routines besides land_control call soil_step?") == ([("soil_step", None)], {"land_control"})
    assert ask("Where is pool%water set outside command?") == ([("pool%water", None)], {"command"})
    assert ask("What does pool_read read other than pool%depth?") == ([("pool_read", None)], {"pool%depth"})
    assert ask("What is outside land_control?") == ([], {"land_control"})


@pytest.mark.parametrize("question, target", [
    ("land_control uses pool%water. Where else is it used?", "pool%water"),
    ("What other routines use pool%water, as land_control does?", "pool%water"),
    ("land_control calls soil_step; who else calls it?", "soil_step"),
])
def test_asking_where_else_is_not_limited_to_the_routine_named(question, target) -> None:
    payload = investigate_source(_index(), question)
    result, = payload["results"]
    assert result["target"] == target and "within" not in result
    assert "not limited to land_control" in payload["notes"][0]


@pytest.mark.parametrize("question", [
    "Does command call soil_step?",
    "Does the command routine ever call soil_step?",
    "Is soil_step called from command?",
    "Is soil_step called by the command subroutine?",
    "Who calls soil_step from command?",
    "Is there a path from command to soil_step?",
])
def test_an_ordinary_word_named_as_the_caller_is_kept(question) -> None:
    payload = investigate_source(_index(), question)
    result, = payload["results"]
    assert (result["target"], result["within"]) == ("soil_step", "command")
    # The chain is reported on its own. The direct callers in land_control are not offered as an answer.
    assert "callers" in result["none_indexed"] and set(result["evidence"]) == {"paths"}
    assert result["evidence"]["paths"] == [{"path": "main -> command -> land_control -> soil_step"}]
    assert "No direct call from command to soil_step is indexed." in result["notes"]


def test_an_ordinary_word_on_either_side_of_a_direct_call() -> None:
    for question, called, caller in (("Does command call land_control?", "land_control", "command"),
                                     ("Does main call command?", "command", "main"),
                                     ("Is command called by main?", "command", "main")):
        result, = investigate_source(_index(), question)["results"]
        assert (result["target"], result["within"]) == (called, caller)
        assert result["counts"]["callers"]["total"] == 1
    result, = investigate_source(_index(), "What does command call?")["results"]
    assert result["target"] == "command" and set(result["evidence"]) == {"callees"}


def test_an_unclear_routine_word_in_a_call_question_is_partial() -> None:
    for question in ("What calls soil_step during command processing?", "Which command calls soil_step?"):
        payload = investigate_source(_index(), question)
        assert payload["status"] == "partial" and [row["target"] for row in payload["results"]] == ["soil_step"]
        gap, = payload["unresolved"]
        assert gap["candidates"] == [{"target": "command", "task": "procedure"}]


# ------------------------------------------- ambiguity, gaps, unsupported

def test_a_component_under_two_records_is_ambiguous_not_chosen() -> None:
    payload = investigate_source(_index(), "Where is variable `depth` set?")
    assert payload["status"] == "ambiguous" and "results" not in payload
    gap = payload["unresolved"][0]
    assert gap["candidate_count"] == 2
    for row in gap["candidates"]:
        again = investigate_source(_index(), target=row["target"], task=row["task"])
        assert again["results"][0]["target"] == row["target"]


def test_a_name_in_two_modules_is_ambiguous_until_scoped() -> None:
    gap = investigate_source(_index(), target="salt_d", task="variable")["unresolved"][0]
    assert {row["within"] for row in gap["candidates"]} == {"salt_module", "output_module"}
    chosen = investigate_source(_index(), target="salt_d", task="variable", within="salt_module")["results"][0]
    assert len(_sites({"results": [chosen]}, "declarations")) == 1
    assert any("do not say which one" in note for note in chosen["notes"])


def test_a_local_with_the_same_name_is_kept_apart() -> None:
    index = _index()
    index.procedures["soil_step"].locals.append(_declared("pool", 3, "type (pool_type)"))
    assert investigate_source(index, target="pool%water", task="variable")["status"] == "ambiguous"
    module = investigate_source(index, target="pool%water", task="variable", within="pool_module")
    assert _sites(module, "writes") == ["land_control.f90:5"]
    local = investigate_source(index, target="pool%water", task="variable", within="soil_step")
    assert _sites(local, "writes") == ["soil_step.f90:20"]
    assert "soil_step.f90:3" in local["results"][0]["evidence"]["declarations"][0]["through"][0]


def test_a_procedure_and_type_share_a_name() -> None:
    gap = investigate_source(_index(), "What is salt_balance?")["unresolved"][0]
    assert gap["reason"] == "ambiguous" and gap["next"]["tool"] == "describe_type"


@pytest.mark.parametrize("question, status", [
    ("Where is pool%missing set?", "not_found"),
    ("What calls soil_stp?", "not_found"),
    ("Which routine reads absent.ini?", "not_found"),
    ("Who uses unit 107?", "unsupported"),
    ("Is pool_type%water used?", "unsupported"),
    ("Why did my run go negative?", "unsupported"),
    ("What does the water variable mean?", "ambiguous"),
    ("Explain command", "ambiguous"),
])
def test_what_cannot_be_settled_returns_no_evidence(question, status) -> None:
    payload = investigate_source(_index(), question)
    assert payload["status"] == status and "results" not in payload


def test_similar_spelling_is_offered_but_never_followed() -> None:
    gap = investigate_source(_index(), "What calls soil_stp?")["unresolved"][0]
    assert gap["similar_spelling"] == ["soil_step"]


def test_a_partly_answered_question_says_partial() -> None:
    payload = investigate_source(_index(), "Do pool.ini and absent.ini get read?")
    assert payload["status"] == "partial"
    assert payload["results"][0]["target"] == "pool.ini" and payload["unresolved"][0]["name"] == "absent.ini"
    assert "command" in investigate_source(_index(), "Which command reads pool.ini?")["notes"][0]


def test_declared_but_never_touched_is_an_explicit_none() -> None:
    result = investigate_source(_index(), target="pool_day%water", task="variable")["results"][0]
    assert {"writes", "inputs", "uses", "outputs"} <= set(result["none_indexed"])
    assert set(result["evidence"]) == {"declarations"}


def test_a_scope_without_sites_is_not_reported_as_found() -> None:
    payload = investigate_source(_index(), "Where is pool%water set in pool_read?")
    result = payload["results"][0]
    assert payload["status"] == "no_evidence" and result["rows_outside_within"] == 4  # two writes, a use, a record write
    assert "writes" in result["none_indexed"]


def test_a_follow_up_about_the_same_routine_is_read() -> None:
    result = investigate_source(_index(), "What calls land_control and what does it call?")["results"][0]
    assert set(result["evidence"]) == {"callers", "callees"}


@pytest.mark.parametrize("compact", [False, True])
def test_incomplete_writers_cannot_give_a_silent_negative(compact) -> None:
    index = _index()
    args = dict(target="pool_day%water", task="variable", section="writes")
    current = investigate_source(index, **args)
    assert current["status"] == "no_evidence" and "coverage_note" not in current
    index.provenance = replace(index.provenance, format_version="11")
    response = _ask(index, compact=compact, **args)["result"]["content"][0]["text"]
    reply = json.loads(response)
    assert reply["status"] == "partial"
    assert "subscript" in reply["coverage_note"] and "swatplus-build" in reply["coverage_note"]
    result = reply["results"][0]
    assert "writes" in result["unavailable"] and "writes" not in result.get("none_indexed", [])


@pytest.mark.parametrize("version", ["6", "11"])
def test_incomplete_writers_keep_known_sites_and_warn_on_every_page(version) -> None:
    index = _index()
    index.provenance = replace(index.provenance, format_version=version)
    for offset in (0, 1):
        reply = investigate_source(index, target="pool%water", task="variable", section="writes", offset=offset, limit=1)
        assert reply["status"] == "partial" and _sites(reply, "writes")
        assert ("logical IF" in reply["coverage_note"]) == (version == "6")
        assert len(json.dumps(reply, separators=(",", ":")).encode()) <= MAX_BYTES
    question = investigate_source(index, "Where is pool%water set in pool_read?")
    assert question["status"] == "partial" and "swatplus-build" in question["coverage_note"]
    assert "coverage_note" not in investigate_source(index, target="soil_step", task="procedure")


def test_older_facts_say_unavailable_instead_of_none() -> None:
    index = _index()
    index.reads_indexed = False
    result = investigate_source(index, target="pool%water", task="variable")["results"][0]
    assert "uses" in result["unavailable"] and "uses" not in result["none_indexed"]
    index.procedures["soil_step"].called_at.clear()
    result = investigate_source(index, target="soil_step", task="procedure")["results"][0]
    assert "callers" in result["unavailable"] and "callers" not in result["none_indexed"]


# ------------------------------------------------------- sites and context

def test_sites_keep_their_lines_text_and_conditions() -> None:
    result = investigate_source(_index(), "What calls soil_step?")["results"][0]
    first, second = result["evidence"]["callers"]
    assert first == {"in": "land_control", "under": ["do j = 1, n @2", "if (mode == 1) then @3"],
                     "sites": [{"at": "land_control.f90:4", "text": "call soil_step (j)"}]}
    # The loop was quoted above, so only its line is repeated. ELSE keeps the test it negates.
    assert second["under"] == ["@2", "else @6 (only if false: if (mode == 1) then @3)"]
    assert second["sites"] == [{"at": "land_control.f90:7", "text": "call soil_step (0)"}]


def test_one_line_in_two_sections_is_cited_twice_and_quoted_once() -> None:
    evidence = investigate_source(_index(), target="pool%water", task="variable")["results"][0]["evidence"]
    use = evidence["uses"][0]["sites"][0]
    assert use == {"at": "land_control.f90:5", "kind": ["assignment: pool%water"], "text_in": "writes"}
    assert evidence["writes"][0]["sites"][0]["text"] == "pool%water = pool%water + rain"


def _copied(lines) -> SourceIndex:
    index = _index()
    for line in lines:
        index.writers["pool%water"].append(f"pool_read:{line}")
        index.writer_statements["pool%water"].append(WriterStatement("pool_read", line, "pool%water = pool%depth"))
        index.copies["pool%water"].append(Copy("pool_read", line, "pool%water", "=", "pool%depth"))
    return index


@pytest.mark.parametrize("lines", [[20], [20, 21], list(range(20, 50))])
def test_one_read_copied_in_several_places_keeps_every_copy(lines) -> None:
    index = _copied(lines)
    traced = [(row["at"], row["via"]["at"]) for row in variable_evidence(index, "pool%water")["possible_copy_inputs"]]
    assert traced == [("pool_read.f90:9", f"pool_read.f90:{line}") for line in lines]
    seen, offset = [], 0
    while offset is not None:
        result, = investigate_source(index, target="pool%water", task="variable", section="possible_copy_inputs",
                                     offset=offset)["results"]
        seen += [(site["at"], site["copied_at"]) for group in result["evidence"]["possible_copy_inputs"]
                 for site in group["sites"]]
        count = result["counts"]["possible_copy_inputs"]
        assert count["total"] == len(lines)
        offset = count.get("next_offset")
    assert seen == traced


def test_a_module_variable_cites_its_file_when_the_facts_give_one() -> None:
    row = investigate_source(_index(), target="pool%water", task="variable")["results"][0]["evidence"]["declarations"][0]
    assert row["at"] == "pool_module.f90:4" and row["units"] == "mm" and row["initial"] == "0."
    assert row["through"] == ["pool (pool_module.f90:12): type (pool_type) :: pool"]


def test_operator_calls_are_labelled() -> None:
    index = _index()
    index.operators.uses.append(OperatorUse("command", 11, "+", "a", "b", "t", "t", function="soil_step"))
    rows = investigate_source(index, "What calls soil_step?")["results"][0]["evidence"]["callers"]
    assert rows[0]["sites"][0]["kind"] == ["operator (+)"]


# --------------------------------------------------- limits and continuation

@pytest.mark.parametrize("target, task, section, total", [
    ("soil_step", "procedure", "callers", 702), ("pool%water", "variable", "uses", 701)])
def test_paging_returns_every_site_once(target, task, section, total) -> None:
    index = _fan_out(_index())
    seen, arguments, pages = [], {"target": target, "task": task, "section": section, "limit": MAX_LIMIT}, 0
    while arguments:
        text = _ask(index, **arguments)["result"]["content"][0]["text"]
        assert len(text) <= MAX_BYTES
        payload = json.loads(text)
        page = _sites(payload, section)
        assert page, "a page must make progress"
        seen += page
        assert payload["results"][0]["counts"][section]["total"] == total
        following = payload["results"][0].get("next")
        arguments = {**following[0]["arguments"], "limit": MAX_LIMIT} if following else None
        pages += 1
    assert len(seen) == len(set(seen)) == total and pages < total


def test_a_high_fan_out_first_reply_is_short_and_continues() -> None:
    index = _fan_out(_index())
    reply = _ask(index, question="What calls soil_step and where is pool%water set and used?", limit=MAX_LIMIT)
    text = reply["result"]["content"][0]["text"]
    payload = json.loads(text)
    assert len(text) <= MAX_BYTES and len(payload["results"]) == 2
    for result in payload["results"]:
        for call in result["next"]:
            assert call["arguments"]["offset"] == result["counts"][call["arguments"]["section"]]["shown"]
            assert "result" in _ask(index, **call["arguments"])
    assert "chars)" in text  # long statements are cut and say by how much


def test_targets_beyond_the_limit_are_listed_not_dropped() -> None:
    payload = investigate_source(_index(), "What do main_x, pool.ini, pool_day.txt, pool%water, pool%depth and "
                                           "pool_day%depth do?")
    covered = {row["target"] for row in payload["results"]}
    left = {row["arguments"]["target"] for row in payload["not_covered"]}
    assert len(covered) <= 3 and payload["not_covered_count"] == len(left)
    assert covered | left == {"pool.ini", "pool_day.txt", "pool%water", "pool%depth", "pool_day%depth"}


def test_deep_context_and_unicode_still_fit_one_row() -> None:
    index = _index()
    depth = 40
    lines = ["subroutine soil_step", *[f"if (flag_{n} == {'9' * 200}) then" for n in range(depth)],
             "x = 1", *["end if"] * depth, "end subroutine soil_step"]
    index.contexts["soil_step"] = procedure_context(1, len(lines), logical_statement_spans("\n".join(lines)))
    index.writers["pool%depth"].append(f"soil_step:{depth + 2}")
    index.writer_statements["pool%depth"].append(WriterStatement("soil_step", depth + 2, "é" * 5000))
    payload = investigate_source(index, target="pool%depth", task="variable", section="writes")
    assert _sites(payload, "writes") == ["command.f90:13", f"soil_step.f90:{depth + 2}"]
    assert payload["results"][0]["evidence"]["writes"][1]["under"][0] == "+34 outer levels omitted"
    assert len(json.dumps(payload, separators=(",", ":"))) <= MAX_BYTES


def test_scanner_warnings_are_counted_inside_the_limit() -> None:
    index = _index()
    index.scanner_warnings += [ScannerWarning("unclosed_block", "m" * 900, "soil_step.f90", n, "soil_step")
                               for n in range(50)]
    warnings = investigate_source(index, "What calls soil_step?")["scanner_warnings"]
    assert warnings["count"] == 50 and len(warnings["first"]) == 2


# -------------------------------------------------------------- bad input

@pytest.mark.parametrize("arguments, words", [
    ({}, "either question or target"),
    ({"question": "a", "target": "b"}, "either question or target"),
    ({"question": "   "}, "either question or target"),
    ({"question": "x" * (MAX_QUESTION_CHARS + 1)}, "at most 500"),
    ({"question": 5}, "must be a string"),
    ({"target": "x" * 257}, "at most 256"),
    ({"target": "soil_step", "task": "guess"}, "task must be one of"),
    ({"target": "soil_step", "section": "callers"}, "needs a task"),
    ({"target": "soil_step", "task": "procedure", "section": "writes"}, "must be one of callers"),
    ({"target": "soil_step", "task": "procedure", "offset": 1}, "needs a section"),
    ({"target": "soil_step", "task": "procedure", "section": "callers", "offset": -1}, "nonnegative"),
    ({"target": "soil_step", "task": "procedure", "section": "callers", "offset": True}, "nonnegative"),
    ({"target": "soil_step", "task": "procedure", "section": "callers", "offset": 99}, "past the end"),
    ({"target": "soil_step", "limit": 0}, "limit must be"),
    ({"target": "soil_step", "limit": MAX_LIMIT + 1}, "limit must be"),
    ({"question": "What calls soil_step?", "within": "main"}, "need target"),
    ({"target": "soil_step", "task": "procedure", "within": "main", "section": "loops"}, "only the callers"),
    ({"query": "soil_step"}, "accepts: limit, offset, question"),
])
def test_bad_arguments_get_an_error_that_names_the_fix(arguments, words) -> None:
    error = _ask(_index(), **arguments)["error"]
    assert error["code"] == INVALID_PARAMS and words in error["message"]


def test_an_unknown_scope_is_not_ignored() -> None:
    for target, task in (("pool%water", "variable"), ("soil_step", "procedure"), ("pool.ini", "file")):
        payload = investigate_source(_index(), target=target, task=task, within="nowhere")
        assert payload["status"] == "not_found" and payload["unresolved"][0]["name"] == "nowhere"


# ----------------------------------------------------- the shipped release

def test_every_citation_from_the_bundled_facts_is_an_indexed_site() -> None:
    index = server.load_bundled_snapshot()
    for question, section in (("Where is aqu_d%rchrg set?", "writes"), ("What calls aqu_1d_control?", "callers"),
                              ("Which routine reads aquifer.aqu?", "reads")):
        payload = investigate_source(index, question)
        sites = _sites(payload, section)
        assert payload["status"] == "found" and sites
        assert all(re.fullmatch(r"\w+\.f90(?:\.in)?:\d+", site) for site in sites)
        target = payload["results"][0]["target"]
        known = {
            "writes": lambda: {f"{index.procedure(p).path}:{n}" for p, n in (
                site.split(":") for site in index.writers_of(target))},
            "callers": lambda: {site.split(" ")[0] for site in index.call_sites_of(target)},
            "reads": lambda: {f"{index.procedure(use.procedure).path}:{use.line}" for use in index.io_for_file(target)},
        }[section]()
        assert set(sites) <= known
