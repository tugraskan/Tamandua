"""Whole-record operators: which function runs, and what it does to each field.

``hrc_a(j) = hrc_a(j) / time%yrs_prt`` runs ``carbon_residue_gl_div``, which
in SWAT+ 62.0.0 never assigns ``plant_root_c`` and multiplies ``emit_c``.
``callers`` answered "none" for it and nothing showed the fields.

Extraction needs the parser. Everything after it -- effects, findings, the
tools, the report -- reads stored facts, and is tested on the bundled snapshot
too, so it runs in the job that has neither parser nor source.
"""

from __future__ import annotations

import io
import json
import os
import re
from pathlib import Path

import pytest

from tamandua.index import build_source_index, load_snapshot, save_rhs, save_snapshot
from tamandua.index.operator_effects import assess, function_effects
from tamandua.index.operator_report import main, operator_report, record_history
from tamandua.index.operators import ExpressionError, parse_expression, statement_expressions
from tamandua.index.trace import trace_variable
from tamandua.mcp.server import (
    dispatch, handle, load_bundled_snapshot, serve, t_callees, t_callers, t_record_operators, t_writers,
)

CORPUS = os.environ.get("SWATPLUS_REFERENCE_CORPUS")


def _corpus_available() -> bool:
    try:
        import swatplus_reference  # noqa: F401
    except ImportError:
        return bool(CORPUS and (Path(CORPUS) / "src").is_dir())
    return True


requires_corpus = pytest.mark.skipif(
    not _corpus_available(), reason="no swatplus-reference-corpus (set SWATPLUS_REFERENCE_CORPUS)")


# ------------------------------------------------------------- expressions

def _shape(node) -> object:
    if node.kind in ("binary", "unary"):
        return (node.value, *map(_shape, node.children))
    if node.kind == "group":
        return _shape(node.children[0])
    if node.kind == "reference":
        return "%".join(name for name, _ in node.parts)
    return node.value or node.kind


@pytest.mark.parametrize("text, shape", [
    ("a + b * c", ("+", "a", ("*", "b", "c"))),
    ("a - b - c", ("-", ("-", "a", "b"), "c")),
    ("a ** b ** c", ("**", "a", ("**", "b", "c"))),
    ("-a * b", ("-", ("*", "a", "b"))),
    ("a // b + c", ("//", "a", ("+", "b", "c"))),
    ("a .add. b + c", (".add.", "a", ("+", "b", "c"))),
    ("a == 1.and.b .EQ. c", (".and.", ("==", "a", "1"), ("==", "b", "c"))),
    ("(a + b) / 1.e-6", ("/", ("+", "a", "b"), "1.e-6")),
    ("x(i, j+1)%y / z", ("/", "x%y", "z")),
    ("'a / b' // c", ("//", "'a / b'", "c")),
])
def test_expressions_follow_fortran_precedence(text, shape):
    assert _shape(parse_expression(text)) == shape


@pytest.mark.parametrize("text", ["a +", "a b", "(a", "a % ", "a ? b"])
def test_what_is_not_an_expression_is_refused(text):
    with pytest.raises(ExpressionError):
        parse_expression(text)


def test_statements_give_up_their_expressions():
    assert statement_expressions("if (a > b) x(i) = y / z") == [
        ("condition", None, "a > b"), ("target", None, "x(i)"), ("assignment", "x(i)", "y / z")]
    assert statement_expressions("call f (a / b, kw = c)") == [
        ("call_argument", None, "a / b"), ("call_argument", None, "c")]
    assert statement_expressions("p => q") == [("target", None, "p")]


# -------------------------------------------------------------- extraction

RECORDS = """\
      module rec_module
        implicit none
        type rec
          real :: a = 0.      !kg |first
          real :: b = 0.      !kg |second
          real :: stor = 0.   !kg |storage at the end
        end type rec
        type other
          real :: a = 0.
          real*8 :: wide = 0.
        end type other
        type (rec), dimension(:), allocatable :: r_d, r_m, r_a
        type (rec) :: recz
        type (other) :: o1, o2
        real :: yrs = 1.; real*8 :: wide = 1.
        interface operator (+)
          module procedure rec_add
        end interface
        interface operator (/)
          module procedure rec_div
        end interface
      contains
        function rec_add (r1, r2) result (r3)
          type (rec), intent (in) :: r1
          type (rec), intent (in) :: r2
          type (rec) :: r3
          r3%a = r1%a + r2%a
          r3%b = r1%b + r2%b
          r3%stor = r1%stor
        end function rec_add
        function rec_div (r1, const) result (r2)
          type (rec), intent (in) :: r1
          real, intent (in) :: const
          type (rec) :: r2
          r2%a = r1%a / const
          r2%a = r1%a / const
          r2%b = r1%b * const
        end function rec_div
      end module rec_module
"""


def _build(tmp_path: Path, **files: str):
    source = tmp_path / "src"
    source.mkdir(parents=True)
    for name, text in {"rec_module": RECORDS, **files}.items():
        (source / f"{name}.f90").write_text(text, encoding="utf-8")
    return build_source_index(source)


def _use(index, procedure: str):
    use, = index.operators.uses_in(procedure)
    return use


def _routine(name: str, body: str, declarations: str = "", uses: str = "use rec_module") -> str:
    return (f"      subroutine {name}\n      {uses}\n      implicit none\n      integer :: j = 1\n"
            f"{declarations}{body}      end subroutine {name}\n")


@requires_corpus
def test_a_record_operator_resolves_by_operand_type(tmp_path):
    index = _build(tmp_path, out=_routine("out", """\
      r_m(j) = r_m(j) + r_d(j) / yrs
      r_a(j) = recz
"""))
    divide, add = sorted(index.operators.uses_in("out"), key=lambda use: use.operator, reverse=True)
    assert (divide.operator, divide.function, divide.left, divide.right) == ("/", "rec_div", "r_d(j)", "yrs")
    # The inner result's type is the function's, which is what types the outer.
    assert (add.function, add.right, add.target) == ("rec_add", "r_d(j) / yrs", "r_m(j)")
    assert add.left_type == "rec_module%rec"


@requires_corpus
def test_ordinary_arithmetic_and_calls_are_not_operators(tmp_path):
    index = _build(tmp_path, out=_routine("out", """\
      x = yrs / 2. + r_d(j)%a * r_d(j+1)%b
      name = 'a' // name
      r_a(j) = rec_div (r_a(j), yrs)
""", "      real :: x\n      character(len=8) :: name\n"))
    assert index.operators.uses == [] and index.operators.gaps == []
    answer = t_callers(index, "rec_div")
    assert answer["callers"] == ["out"]  # an ordinary call stays one
    assert answer["operator_callers"] == "none" and "operator_call_sites" not in answer


@requires_corpus
@pytest.mark.parametrize("body, declarations, uses, reason", [
    # No implicit conversion chooses an overload: an integer is not a real.
    ("r_a(j) = r_a(j) / j", "", "use rec_module", "no visible overload accepts rec_module%rec and integer"),
    ("r_a(j) = r_a(j) / big", "real*8 :: big", "use rec_module", "and real(8)"),
    ("r_a(j) = r_a(j) / big", "real(8) :: big", "use rec_module", "and real(8)"),
    ("r_a(j) = r_a(j) / big", "double precision :: big", "use rec_module", "and real(8)"),
    # A local the scanner skips still hides the module variable `yrs`.
    ("r_a(j) = r_a(j) / yrs", "real(8) :: yrs", "use rec_module", "and real(8)"),
    ("r_a(j) = r_a(j) / list", "real, dimension(3) :: list", "use rec_module", "and real(:)"),
    ("r_a(j) = r_a(j) / wide", "", "use rec_module", "and real(8)"),
    ("r_a(j) = r_a(j) / o1%wide", "", "use rec_module", "and real(8)"),
    ("o1 = o1 + o2", "", "use rec_module", "no visible overload"),
    ("r_a = r_a + r_d", "", "use rec_module", "rec_module%rec(:)"),
    ("r_a(j) = r_a(j) - r_d(j)", "", "use rec_module", "no interface for operator (-) is visible"),
    ("r_a(j) = r_a(j) + r_d(j)", "", "use rec_module, only : r_a, r_d", "no interface for operator (+) is visible"),
    ("r_a(j) = r_a(j) / mystery(j)", "", "use rec_module", "the result type of mystery is not known"),
    ("one = one + r_d(j)", "class (rec), pointer :: one", "use rec_module", "polymorphic"),
    ("associate (p => r_d(j)); r_a(j) = r_a(j) + p; end associate", "", "use rec_module", "ASSOCIATE"),
])
def test_what_cannot_be_settled_is_left_unresolved(tmp_path, body, declarations, uses, reason):
    index = _build(tmp_path, out=_routine("out", f"      {body}\n", f"      {declarations}\n", uses))
    use = _use(index, "out")
    assert use.function is None and reason in use.reason
    answer = t_callees(index, "out")
    assert "operator_callees" not in answer and reason in answer["operator_unresolved"][0]


@requires_corpus
def test_a_lone_possible_overload_is_not_a_call(tmp_path):
    index = _build(tmp_path, out=_routine("out", "      r_a(j) = r_a(j) / mystery(j)\n"))
    assert _use(index, "out").candidates == ("rec_div",)
    answer = t_callers(index, "rec_div")
    assert answer["callers"] == "none" and answer["operator_callers"] == "none"
    assert "result type of mystery" in answer["operator_unresolved"][0]
    row, = t_writers(index, "r_a")["assignments"]
    assert "unresolved" in row["operators"][0] and "possible: rec_div" in row["operators"][0]
    report = operator_report(index, function="rec_div")
    assert report["summary"]["unresolved"] == 1
    assert {item["disposition"] for item in report["functions"][0]["findings"]} == {"unknown"}


TWIN = """\
      module twin_module
        use rec_module
        implicit none
        real :: yrs = 2.
        interface operator (+)
          module procedure twin_add
        end interface
      contains
        function twin_add (r1, r2) result (r3)
          type (rec), intent (in) :: r1, r2
          type (rec) :: r3
          r3 = r1
        end function twin_add
      end module twin_module
"""


@requires_corpus
def test_two_matching_overloads_and_two_same_named_variables_stay_ambiguous(tmp_path):
    index = _build(tmp_path, twin=TWIN.replace("use rec_module", "use rec_module, only : rec"), out=_routine(
        "out", "      r_a(j) = r_a(j) + r_d(j)\n", uses="use rec_module\n      use twin_module"), late=_routine(
        "late", "      r_a(j) = r_a(j) / yrs\n", uses="use rec_module\n      use twin_module"))
    use = _use(index, "out")
    assert "more than one visible overload" in use.reason and use.candidates == ("rec_add", "twin_add")
    assert "yrs is visible from several modules" in _use(index, "late").reason


@requires_corpus
def test_private_and_conditional_overloads_are_not_used(tmp_path):
    private = RECORDS.replace("implicit none", "implicit none\n        private :: operator (/)", 1)
    index = _build(tmp_path / "private", rec_module=private, out=_routine("out", "      r_a(j) = r_a(j) / yrs\n"))
    assert "no interface for operator (/)" in _use(index, "out").reason
    guarded = RECORDS.replace("          module procedure rec_div\n",
                              "#ifdef FAST\n          module procedure rec_div\n#endif\n")
    index = _build(tmp_path / "guarded", rec_module=guarded, out=_routine("out", "      r_a(j) = r_a(j) / yrs\n"))
    use = _use(index, "out")
    assert "conditional compilation" in use.reason and use.candidates == ("rec_div",)


@requires_corpus
def test_a_renamed_import_and_a_type_shared_by_name(tmp_path):
    index = _build(tmp_path, out=_routine("out", "      mine(j) = mine(j) + r_d(j)\n",
                                          uses="use rec_module, mine => r_a"),
                   clash=RECORDS.replace("rec_module", "clash_module").replace("r_d, r_m, r_a", "c_a")
                   .replace("rec_add", "clash_add").replace("rec_div", "clash_div"),
                   both=_routine("both", "      c_a(j) = c_a(j) / yrs\n", uses="use clash_module"))
    assert _use(index, "out").function == "rec_add"
    # Same type name, another module, so another overload.
    assert _use(index, "both").function == "clash_div"
    assert _use(index, "both").left_type == "clash_module%rec"


# ----------------------------------------------------------- field effects

def _effects(index, name: str):
    effects = function_effects(index, name)
    return ({item.name: (item.status, item.operations) for item in effects.fields},
            [(item.kind, item.field) for item in effects.findings], effects)


@requires_corpus
def test_a_faulty_divide_is_described_field_by_field(tmp_path):
    index = _build(tmp_path, out=_routine("out", "      r_a(j) = r_a(j) / yrs\n      write (100,*) r_a(j)\n"))
    fields, findings, effects = _effects(index, "rec_div")
    assert fields == {"a": ("assigned", ["divide"]), "b": ("assigned", ["multiply"]), "stor": ("missing", [])}
    assert findings == [("repeated_assignment", "a"), ("unexpected_operation", "b"), ("missing_assignment", "stor")]
    repeat, wrong, missing = effects.findings
    assert [row["at"] for row in repeat.evidence] == ["rec_module.f90:35", "rec_module.f90:36"]
    assert wrong.evidence == [{"at": "rec_module.f90:37", "statement": "r2%b = r1%b * const"}]
    assert missing.evidence[0]["at"] == "rec_module.f90:6" and "default (0.)" in missing.message
    # The add function carries storage and is otherwise clean: nothing found.
    fields, findings, _ = _effects(index, "rec_add")
    assert fields["stor"] == ("assigned", ["carry"]) and findings == []


def _custom(tmp_path, body: str, symbol: str = "/", arguments: str = "r1, const"):
    """RECORDS with ``rec_div``'s body, and optionally its operator, replaced."""
    start = RECORDS.index("          r2%a = r1%a / const")
    end = RECORDS.index("        end function rec_div")
    text = RECORDS[:start] + body + RECORDS[end:]
    text = text.replace("interface operator (/)", f"interface operator ({symbol})")
    return _build(tmp_path, rec_module=text.replace("rec_div (r1, const)", f"rec_div ({arguments})"))


KEEP = "          r2%b = r1%b / const\n          r2%stor = r1%stor\n"


@requires_corpus
@pytest.mark.parametrize("body, expected", [
    ("r2%a = r1%b / const", [("other_field_used", "a")]),
    ("r2%a = const / r1%a", [("operands_reversed", "a")]),
    ("r2%a = (r1%a) / const", []),
    ("r2%a = r1%a", []),  # an explicit carry is a choice
    ("if (const > 0.) then\n r2%a = r1%a / const\n else\n r2%a = 0.\n end if", []),
    ("if (const > 0.) r2%a = r1%a / const", [("conditional_assignment", "a")]),
    ("select case (int(const))\n case (1)\n r2%a = r1%a\n case default\n r2%a = r1%a / const\n end select", []),
    ("r2%a = r1%a\n r2%a = r2%a / const", []),  # built in two steps
    ("r2%a = r1%a / const\n r2%a = 0.", [("overwritten_assignment", "a")]),
    ("r2 = r1", []),  # the whole record is assigned
    ("call fill (r2)", []),  # may be set there: unknown, not missing
])
def test_valid_shapes_are_not_reported_and_faulty_ones_are(tmp_path, body, expected):
    index = _custom(tmp_path, "".join(f"          {line.strip()}\n" for line in body.split("\n")) + KEEP)
    assert _effects(index, "rec_div")[1] == expected


@requires_corpus
def test_an_operator_with_no_usual_meaning_is_not_judged(tmp_path):
    index = _custom(tmp_path, "          r2%a = r1%a * const\n" + KEEP, symbol="//")
    assert _effects(index, "rec_div")[1] == []


# --------------------------------------------------- suspicious or accounted

def _verdict(index, field: str = "stor") -> tuple[str, str]:
    use = index.operators.uses_of("rec_div")[0]
    effects = function_effects(index, "rec_div")
    finding = next(item for item in effects.findings if item.field == field)
    row = assess(index, effects, finding, use)
    return row["disposition"], row["reason"]


SET = "      r_d(j)%stor = 5.\n"
DIVIDE = "      r_a(j) = r_a(j) / yrs\n"
STORE = "      r_a(j)%stor = 1.\n"
PRINT = "      write (100,*) r_a(j)\n"


@requires_corpus
@pytest.mark.parametrize("body, disposition, reason", [
    (SET + DIVIDE + PRINT, "needs_review", "is output and nothing in out assigns"),
    (DIVIDE + STORE + PRINT, "explained", "The caller assigns r_a%stor itself at out.f90:6"),
    (DIVIDE + PRINT + STORE, "unknown", "after it is output at out.f90:6"),
    (DIVIDE + "      if (yrs > 1.) r_a(j)%stor = 1.\n" + PRINT, "unknown", "narrower guard"),
    (SET + DIVIDE, "explained", "No indexed statement outputs r_a or passes it on"),
    (SET + DIVIDE + "      r_m(j) = r_a(j)\n", "unknown", "is not output itself"),
    (SET + DIVIDE + "      deallocate (r_a)\n", "explained", "deallocated at out.f90:7"),
    (DIVIDE + PRINT, "explained", "only ever holds its zero default"),
    # A routine handed the field may set it, so it is not "never set".
    ("      call fill (r_d(j)%stor)\n" + DIVIDE + PRINT, "needs_review", "is output"),
])
def test_exceptions_are_told_apart_from_suspicious_cases(tmp_path, body, disposition, reason):
    found = _verdict(_build(tmp_path, out=_routine("out", body)))
    assert found[0] == disposition and reason in found[1]


@requires_corpus
@pytest.mark.parametrize("body, disposition, reason", [
    # The field alone is output, or passed on, before the caller sets it.
    (DIVIDE + "      write (100,*) r_a(j)%stor\n" + STORE, "unknown", "after it is output at out.f90:6"),
    (DIVIDE + "      x = r_a(j)%stor\n" + STORE + PRINT, "unknown", "after it is read at out.f90:6"),
    (DIVIDE + "      if (r_a(j)%stor > 0.) x = 1.\n" + STORE + PRINT, "unknown", "after it is read at out.f90:6"),
    (DIVIDE + "      r_m(j) = r_a(j)\n" + STORE + PRINT, "unknown", "after it is read at out.f90:6"),
    (DIVIDE + "      r_a(j)%stor = r_a(j)%stor + 1.\n" + PRINT, "unknown", "also reads it"),
    (DIVIDE + "      r_a(j)%stor = r_a(j)%stor + 1.\n" + STORE + PRINT, "unknown", "also reads it"),
    (SET + DIVIDE + "      x = list(int(r_a(j)%stor))\n", "unknown", "is not output itself"),
    # Another field's output does not use this one.
    (DIVIDE + "      write (100,*) r_a(j)%a\n" + STORE + PRINT, "explained", "itself at out.f90:7"),
    # Another element, or one that cannot be shown to be the same.
    (SET + "      r_a(1) = r_a(1) / yrs\n      r_a(2)%stor = 1.\n      write (100,*) r_a(1)\n",
     "needs_review", "nothing in out assigns"),
    ("      r_a(1) = r_a(1) / yrs\n      r_a(2)%stor = 1.\n      r_a(1)%stor = 1.\n" + PRINT,
     "explained", "itself at out.f90:7"),
    (DIVIDE + "      r_a(k)%stor = 1.\n" + PRINT, "unknown", "same element"),
    (DIVIDE + "      j = j + 1\n" + STORE + PRINT, "unknown", "after j, which selects the element"),
    (DIVIDE + "      read (100,*) j\n" + STORE + PRINT, "unknown", "after j, which selects the element"),
    (DIVIDE + "      R_A( J )%STOR = 1.\n" + PRINT, "explained", "itself at out.f90:6"),
    (DIVIDE + "      r_a%stor = 1.\n" + PRINT, "explained", "itself at out.f90:6"),
    # The assignment may be skipped, or run for another pass of the loop.
    ("      do j = 1, 2\n" + DIVIDE + "      end do\n" + STORE + PRINT, "unknown", "outside the branch or loop"),
    ("      do j = 1, 2\n" + DIVIDE + STORE + PRINT + "      end do\n", "explained", "itself at out.f90:7"),
    ("      if (yrs > 1.) then\n" + DIVIDE + "      return\n      end if\n" + STORE + PRINT,
     "unknown", "outside the branch or loop"),
    ("      if (yrs > 1.) r_a(j) = r_a(j) / yrs\n" + STORE + PRINT, "explained", "itself at out.f90:6"),
    (DIVIDE + "      if (yrs > 1.) return\n" + STORE + PRINT, "unknown", "after another branch"),
    # A routine called in between can print or copy a module record.
    (DIVIDE + "      call show\n" + STORE + PRINT, "unknown", "after a call"),
    ("      r_a(j) = r_a(j) / yrs; write (100,*) r_a(j)%stor\n" + STORE, "unknown", "share the operator's line"),
    # A second operator on the element carries the field and is harmless.
    (DIVIDE + "      r_a(j) = r_a(j) + r_d(j)\n" + STORE + PRINT, "explained", "itself at out.f90:7"),
    (DIVIDE + "      r_a(k) = r_a(k) + r_d(j)\n" + STORE + PRINT, "unknown", "after it is read at out.f90:6"),
    (DIVIDE + "      r_a(j) = recz\n" + STORE + PRINT, "unknown", "after the record is replaced at out.f90:6"),
])
def test_only_a_proven_replacement_explains_an_error(tmp_path, body, disposition, reason):
    show = {"show": _routine("show", "      write (100,*) r_a(1)\n")} if "call show" in body else {}
    out = _routine("out", body).replace("integer :: j = 1\n", "integer :: j = 1, k = 2; real :: x, list(9)\n")
    found = _verdict(_build(tmp_path, out=out, **show))
    assert found[0] == disposition and reason in found[1]


@requires_corpus
def test_a_second_operator_that_spreads_the_field_is_not_harmless(tmp_path):
    spread = RECORDS.replace("r3%b = r1%b + r2%b", "r3%b = r1%b + r1%stor")
    index = _build(tmp_path, rec_module=spread, out=_routine(
        "out", DIVIDE + "      r_a(j) = r_a(j) + r_d(j)\n" + STORE + PRINT))
    assert _verdict(index)[0] == "unknown"


LEDGER = """\
module test_ledger
 implicit none
 type ledger
   real :: flux=0., store=0.
 end type
 interface operator (/)
   module procedure ledger_div
 end interface
contains
 function ledger_div(a,b) result(c)
   type(ledger),intent(in):: a
   real,intent(in):: b
   type(ledger):: c
   c%flux = a%flux * b
   c%store = a%store
 end function ledger_div
end module test_ledger

subroutine emit_first()
 use test_ledger
 implicit none
 type(ledger) :: before, totals
 before%flux=8.
 totals = before / 2.
 write(*,*) totals%flux
 totals%flux = 0.
end subroutine emit_first

subroutine other_row()
 use test_ledger
 implicit none
 type(ledger) :: budget(2)
 budget(1)%flux=8.
 budget(1) = budget(1) / 2.
 budget(2)%flux = 0.
 write(*,*) budget(1)
end subroutine other_row

subroutine restore_before()
 use test_ledger
 implicit none
 type(ledger) :: balance
 balance%flux=8.
 balance = balance / 2.
 balance%flux=4.
 write(*,*) balance
end subroutine restore_before
"""


@requires_corpus
def test_the_reviewers_ledger(tmp_path):
    """Compiled, the first two print 16 instead of 4; all three were called explained."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "ledger.f90").write_text(LEDGER, encoding="utf-8")
    finding, = operator_report(build_source_index(source))["functions"][0]["findings"]
    assert finding["disposition"] == "needs_review"
    assert {site["procedure"]: site["disposition"] for site in finding["sites"]} == {
        "emit_first": "unknown", "other_row": "needs_review", "restore_before": "explained"}


@requires_corpus
def test_an_uncalled_function_is_explained_and_a_mere_repeat_is_harmless(tmp_path):
    index = _build(tmp_path)
    report = operator_report(index, function="rec_div")
    assert {item["disposition"] for item in report["functions"][0]["findings"]} == {"explained"}
    body = "          r2%a = r1%a / const\n          r2%a = r1%a / const\n" + KEEP
    index = _custom(tmp_path / "clean", body)
    (tmp_path / "clean" / "src" / "out.f90").write_text(_routine("out", DIVIDE + PRINT), encoding="utf-8")
    index = build_source_index(tmp_path / "clean" / "src")
    assert _verdict(index, "a") == ("explained", "Both assignments are the same and every field is assigned.")


@requires_corpus
def test_a_record_history_keeps_reset_replacement_and_deallocation_apart(tmp_path):
    index = _build(tmp_path, out=_routine("out", """\
      r_m(j) = r_m(j) + r_d(j)
      if (yrs > 1.) then
        r_m(j) = r_m(j) / yrs
        write (100,*) r_m(j)
        r_m(j) = recz
      end if
      r_a(j) = r_a(j) + r_d(j)
      deallocate (r_a)
"""))
    history = record_history(index, "r_m")
    assert [row["event"] for row in history["events"]] == ["accumulate", "average", "output", "reset"]
    assert history["events"][1]["guards"] == ["if (yrs > 1.) then (line 6)"]
    assert "guards" not in history["events"][0] and history["observations"] == []
    freed, *_ = record_history(index, "r_a")["observations"]
    assert freed["disposition"] == "explained" and "deallocated" in freed["message"]
    # Once something assigns it, `recz` is no longer known to be zero.
    index = _build(tmp_path / "set", out=_routine("out", "      recz%a = 1.\n      r_m(j) = r_m(j) + r_d(j)\n"
                                                         "      r_m(j) = recz\n"))
    history = record_history(index, "r_m")
    assert [row["event"] for row in history["events"]] == ["accumulate", "replace"]
    assert history["observations"][0]["disposition"] == "unknown"


# ---------------------------------------------- snapshots, old and new

@requires_corpus
def test_operators_survive_the_round_trip_without_the_source(tmp_path):
    index = _build(tmp_path, out=_routine("out", DIVIDE + PRINT + "      r_m(j) = r_m(j) / mystery(j)\n"))
    path = save_snapshot(index, tmp_path / "swatplus-facts.json")
    save_rhs(index, tmp_path / "swatplus-rhs.json")
    loaded = load_snapshot(path)
    assert loaded.operators == index.operators
    assert operator_report(loaded) == operator_report(index)


def _older(tmp_path: Path) -> Path:
    """The bundled facts as format 8 shipped them: no operators section."""
    import tamandua
    source = Path(tamandua.__file__).parent / "data" / "swatplus-facts.json"
    payload = json.loads(source.read_text(encoding="utf-8"))
    del payload["operators"]
    payload["index_format"] = payload["provenance"]["format_version"] = "8"
    path = tmp_path / "swatplus-facts.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_format_8_facts_load_and_say_what_they_lack(tmp_path, capsys):
    path = _older(tmp_path)
    index = load_snapshot(path)
    assert index.operators is None
    answer = t_callers(index, "carbon_residue_gl_div")
    assert answer["callers"] == "none" and "not indexed" in answer["operator_calls"]
    assert "not indexed" in t_callees(index, "hru_carbon_output")["operator_calls"]
    # A subroutine cannot be an operator function; its answer is unchanged.
    assert set(t_callers(index, "hru_carbon_output")) == {"procedure", "callers", "call_sites"}
    assert "not indexed" in t_record_operators(index, "carbon_residue_gl_div")["operators"]
    assert "not indexed" in t_writers(index, "hrc_a%emit_c")["record_operators"]
    assert any("older facts" in note for note in trace_variable(index, "hrc_a%emit_c")["notes"])
    with pytest.raises(SystemExit) as stopped:
        main(["--facts", str(path)])
    assert stopped.value.code == 1 and "not indexed" in capsys.readouterr().out


def test_facts_without_the_sidecar_still_resolve_but_decide_less(tmp_path):
    import tamandua
    data = Path(tamandua.__file__).parent / "data" / "swatplus-facts.json"
    path = tmp_path / "swatplus-facts.json"
    path.write_bytes(data.read_bytes())
    index = load_snapshot(path)
    report = operator_report(index, function="carbon_residue_gl_div")
    assert report["status"].startswith("partial") and report["summary"]["resolved"] == 2
    missing = next(item for item in report["functions"][0]["findings"] if item["kind"] == "missing_assignment")
    assert missing["disposition"] == "unknown"


# --------------------------------------------------- the released source

@pytest.fixture(scope="module")
def bundled():
    return load_bundled_snapshot()


def test_the_bundled_snapshot_resolves_the_release(bundled):
    """gfortran 62.0.0 agrees call for call; see record_operators_experiment.md."""
    facts = bundled.operators
    assert len(facts.functions) == len(facts.interfaces) == 89
    assert len(facts.uses) == 1063 and all(use.resolved for use in facts.uses) and facts.gaps == []


def test_the_carbon_residue_divide(bundled):
    fields, findings, _ = _effects(bundled, "carbon_residue_gl_div")
    assert fields["plant_root_c"] == ("missing", []) and fields["emit_c"] == ("assigned", ["multiply"])
    assert findings == [("repeated_assignment", "plant_surf_c"), ("missing_assignment", "plant_root_c"),
                        ("unexpected_operation", "emit_c")]
    answer = t_callers(bundled, "carbon_residue_gl_div")
    assert answer["callers"] == "none"
    assert answer["operator_call_sites"] == [
        "hru_carbon_output.f90:89 (hru_carbon_output) operator (/)",
        "lsu_carbon_output.f90:134 (lsu_carbon_output) operator (/)"]
    # Its siblings do the same job correctly and are not reported.
    for name in ("carbon_soil_gl_div", "carbon_plant_gl_div", "carbon_soil_flux_div", "carbon_residue_gl__add"):
        assert _effects(bundled, name)[1] == []


def test_the_release_separates_storage_handled_by_the_caller(bundled):
    report = operator_report(bundled, function="hruout_waterbal_div")
    finding = next(item for item in report["functions"][0]["findings"] if item["field"] == "sw_init")
    sites = {site["at"]: site["disposition"] for site in finding["sites"]}
    assert sites["hru_output.f90:238"] == "explained"  # sw_init is saved and restored around it
    assert sites["hru_lte_output.f90:142"] == "needs_review"


def test_the_release_storage_exceptions_need_a_real_replacement(bundled):
    def sites(function: str) -> dict:
        report = operator_report(bundled, function=function)
        return {(item["field"], site["at"]): site for item in report["functions"][0]["findings"] for site in item["sites"]}

    storage = ("sw_init", "sw_final", "sno_init", "sno_final")
    divided = sites("hruout_waterbal_div")
    for at in ("hru_output.f90:238", "lsu_output.f90:219", "basin_output.f90:207"):
        assert {divided[name, at]["disposition"] for name in storage} == {"explained"}
    # `ruwb_d%sw_final = ruwb_d%sw_final + ...` adds to the value; it does not replace it.
    added = sites("hruout_waterbal_mult")["sw_final", "lsu_output.f90:40"]
    assert added["disposition"] == "unknown" and "also reads it" in added["reason"]


def test_a_component_shows_the_operators_that_set_its_record(bundled):
    rows = t_writers(bundled, "hrc_a%emit_c")["record_operators"]
    assert {"at": "hru_carbon_output:89", "record": "hrc_a", "operators": [
        "operator (/) calls carbon_residue_gl_div (carbon_module.f90:502-512)"]} in rows
    trace = trace_variable(bundled, "hrc_a%emit_c", section="possible_record_writes")
    write = next(row for row in trace["possible_record_writes"] if row["line"] == 89)
    effect = write["operators"][0]["field_effect"]
    assert effect["assignments"] == [{"at": "carbon_module.f90:511", "operation": "multiply",
                                      "statement": "hru2%emit_c = hru1%emit_c * const"}]


# ------------------------------------------------------ delivery

def test_the_server_answers_in_both_modes_and_in_a_batch(bundled):
    def ask(name: str, arguments: dict, compact: bool) -> str:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        out = io.StringIO()
        serve(bundled, io.StringIO(json.dumps(request) + "\n"), out, compact)
        return json.loads(out.getvalue())["result"]["content"][0]["text"]

    target = {"procedure": "carbon_residue_gl_div"}
    assert json.loads(ask("record_operators", target, True)) == json.loads(ask("record_operators", target, False))
    compact = ask("callers", target, True)
    assert "callers=none" in compact and "operator_callers=hru_carbon_output,lsu_carbon_output" in compact
    item, = json.loads(ask("batch", {"calls": [{"name": "record_operators", "arguments": target}]}, True))["results"]
    assert item["result"]["field_count"] == 6
    applied = dispatch(bundled, "record_operators", {"procedure": "hru_carbon_output"})["applies"]
    assert len(applied) == 16 and any("findings" in row for row in applied)
    unknown = handle(bundled, {"id": 1, "method": "tools/call", "params": {
        "name": "record_operators", "arguments": {"procedure": "nope"}}}, False)
    assert "no" in unknown["result"]["content"][0]["text"]


def test_the_offline_report_writes_both_forms(tmp_path, capsys):
    out = tmp_path / "carbon.md"
    assert main(["--module", "carbon_module", "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    for expected in ("hru2%emit_c = hru1%emit_c * const", "hru_carbon_output.f90:89", "never assigns plant_root_c",
                     "no finding confirms a model error", "all zero defaults and never assigned"):
        assert expected in text
    capsys.readouterr()
    assert main(["--record", "hrc_a", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [item["record"] for item in report["records"]] == ["hrc_a"]
    assert [row["event"] for row in report["records"][0]["events"]] == [
        "accumulate", "average", "output", "output", "reset", "allocate"]
    with pytest.raises(SystemExit):
        main(["--function", "nope"])


@pytest.mark.parametrize("text, found", [
    ("x = one(near(i))%loss", True), ("x = one(a(b(1)))%loss", True), ("x = one%loss", True), ("x = one(i)%loss", True),
    ("x = max(one(f(2, 3))%loss, 0.)", True), ("x = one(near(i))%gain", False), ("x = one(loss(i))", False)])
def test_a_field_is_seen_behind_nested_subscripts(text, found):
    from tamandua.index.operator_effects import _without_subscripts
    assert bool(re.search(r"\bone%loss\b", _without_subscripts(text))) is found
