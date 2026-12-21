from tamandua.index.context import procedure_context
from tamandua.index.reads import logical_statement_spans


SOURCE = """\
subroutine demo
  outside = 1
  outer: do i = 1, n
    if (check(i, ')') .and. &
        & ready(i)) then
      first = 1
    else if (fallback(i)) then
      select case (code(i))
      case ('a;!', 'b')
        do while (again(i))
          if (guard(i)) value = 1
        end do
      case default
        value = 2
      end select
    else
      if (guard(i)) value = 3; extra = 4
    end if
  end do outer
end subroutine demo
"""


def test_context_has_balanced_ranges_and_source_order():
    context = procedure_context(1, 20, logical_statement_spans(SOURCE))
    assert context.at(2) == ("available", [], [])
    assert [item.line for item in context.at(5)[1]] == [3]  # continued IF header
    assert [(item.kind, item.line) for item in context.at(6)[1]] == [("do", 3), ("if", 4)]

    status, items, notes = context.at(11)
    assert status == "available" and not notes
    assert [(item.kind, item.line) for item in items] == [
        ("do", 3), ("else if", 7), ("select case", 8), ("case", 9),
        ("do", 10), ("logical if", 11),
    ]
    prior, = items[1].prior_tests_false
    assert (prior.line, prior.statement) == (4, "if (check(i, ')') .and. ready(i)) then")
    assert items[3].statement == "case ('a;!', 'b')"
    assert items[-1].statement == "if (guard(i)) value = 1"
    assert [item.line for item in context.at(12)[1]] == [3, 7, 8, 9]  # END DO
    assert [(item.kind, item.line) for item in context.at(14)[1]] == [
        ("do", 3), ("else if", 7), ("select case", 8), ("case default", 13),
    ]

    status, items, notes = context.at(17)
    assert status == "ambiguous" and notes[0].line == 17
    assert [(item.kind, item.line) for item in items] == [("do", 3), ("else", 16)]
    assert [item.line for item in items[1].prior_tests_false] == [4, 7]
    assert context.at(19) == ("available", [], [])  # END DO OUTER
    assert context.at(21) == ("outside_procedure", [], [])


def test_unsupported_and_unbalanced_source_is_reported():
    partial = "do i = 1, n\nwhere (mask) value = 1\nend do\n"
    result = procedure_context(1, 3, logical_statement_spans(partial))
    status, frames, notes = result.at(2)
    assert status == "partial" and [item.kind for item in frames] == ["do"]
    assert notes[0].line == 2 and "where (mask)" in notes[0].message

    for source in ("if (x) then\nx = 1\nend do", "do 100 i = 1, n\nx = 1\n100 continue",
                   "#ifdef ALTERNATE\nx = 1\n#endif", "do\nx = 1"):
        result = procedure_context(1, 3, logical_statement_spans(source))
        status, frames, notes = result.at(2)
        assert status == "unresolved" and frames == []
        assert notes and notes[0].line in (1, 3)
