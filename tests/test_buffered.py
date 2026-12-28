"""Guarded internal retries consume one physical input row."""

import os
from pathlib import Path

import pytest

from tamandua.index import build_source_index
from tamandua.index.buffered import buffered_reads
from tamandua.index.compare import _Inputs, _Side
from tamandua.index.layouts import file_layout, layout_json
from tamandua.index.reads import logical_statement_spans
from tamandua.index.snapshot import load_snapshot, save_snapshot


TYPES = """\
module types
  type item
    integer :: id
    real :: fraction
    character(len=16) :: label
  end type item
  type settings
    integer :: mode
  end type settings
  type(item) :: rows(10)
  type(settings) :: opts
end module types
"""

SOURCE = """\
subroutine load_items
  use types
  integer :: i, j, n, rc, eof
  character(len=200) :: buf
  character(len=20) :: words(10)
  open(42,file='items.dat')
  do i=1,10
    read(42,'(a)',iostat=eof) buf
    if (eof < 0) exit
    read(buf,*,iostat=rc) rows(i)
    if (rc /= 0 .and. opts%mode /= 0) then
      call split_line(buf,words,n)
      if (n == 2) then
        buf = ""
        do j=1,n
          buf = trim(buf)//" "//trim(words(j))
          if (j==1) buf = trim(buf)//" 0.35"
        end do
        read(buf,*,iostat=rc) rows(i)
      end if
    end if
    if (rc /= 0) then
      write(6,*) "error"
      error stop "failed"
    end if
  end do
  close(42)
end subroutine load_items
"""


def test_retry_requires_an_unbroken_chain():
    info = buffered_reads(logical_statement_spans(SOURCE))[8]
    assert info["parse_line"] == 10
    assert info["error_stop_line"] == 24
    assert info["retry"] == dict(when_nonzero="opts%mode", width=2, insert_after=1,
                                  defaults=["0.35"], guard_line=11, parse_line=19)
    for changed in (
        SOURCE.replace("if (eof < 0) exit", "if (eof < 0) exit\n    buf = other"),
        SOURCE.replace("opts%mode /= 0", "opts%mode == 0"),
        SOURCE.replace("j==1", "j==3"),
        SOURCE.replace("rows(i)", "rows(j)", 1),
        SOURCE.replace("error stop", "print *,"),
        SOURCE.replace("0.35", "0..35"),
    ):
        assert not buffered_reads(logical_statement_spans(changed))


@pytest.mark.skipif(not os.getenv("SWATPLUS_REFERENCE_CORPUS"), reason="requires parser")
def test_buffered_layout_is_available_from_base_facts(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "types.f90").write_text(TYPES)
    (src / "load_items.f90").write_text(SOURCE)
    index = build_source_index(src, Path(os.environ["SWATPLUS_REFERENCE_CORPUS"]))
    path = tmp_path / "facts.json"
    save_snapshot(index, path)
    saved = load_snapshot(path)
    read, = [use for use in saved.io_for_file("items.dat") if use.op == "read"]
    assert read.fields == ("buf",)
    record, = layout_json(file_layout(saved, "items.dat"))["records"]
    assert record["at"] == "load_items.f90:8" and record["complete"]
    assert [c["name"] for c in record["columns"]] == ["id", "fraction", "label"]
    assert record["buffered"] == buffered_reads(logical_statement_spans(SOURCE))[8]
    single, = _Inputs(_Side(saved), links=False).files["items.dat"].reads
    assert single.buffer == "buf" and len(single.record.columns) == 3
    read.buffered["retry"]["width"] = 7
    assert not file_layout(saved, "items.dat").records[0].complete
