"""Recognize a whole-line read, an internal parse and a guarded retry.

Match executable statements in order. An intervening transformation or a
different retry is a reason to withhold the layout. Neither the filename,
the procedure name nor the number of fields identifies this pattern.
"""

from __future__ import annotations

import re
from typing import Any, Sequence

from tamandua.index.reads import LogicalStatement


def buffered_reads(statements: Sequence[LogicalStatement]) -> dict[int, dict[str, Any]]:
    found = {}
    for pos, start in enumerate(statements):
        if not start.text.lower().startswith("read") or "(a)" not in start.text.lower():
            continue
        match = re.fullmatch(r"""read\(\d+,['"]\(a\)['"],iostat=(\w+)\)([a-z]\w*)""",
                             re.sub(r"\s+", "", start.text.lower()))
        if not match:
            continue
        eof, buffer = match.groups()
        # Strip spaces outside strings only. In particular, the separators in
        # the concatenated fields and inserted defaults must survive.
        parts = statements[pos:pos + 24]
        lines = [re.sub(r"""("[^"]*"|'[^']*')|\s+""", lambda m: m[1] or "", s.text.lower()).replace("'", '"')
                 for s in parts]
        if len(lines) < 14 or lines[1] != f"if({eof}<0)exit":
            continue
        cr = f"index({buffer},achar(13))"
        first = 3 if lines[2] == f'if({cr}>0){buffer}({cr}:)=" "' else 2
        primary = re.fullmatch(rf"read\({buffer},\*,iostat=(\w+)\)(\w+\(\w+\))", lines[first])
        if not primary:
            continue
        ios, target = primary.groups()
        retry = _retry(lines[first:], buffer, ios, target)
        if retry is None:
            continue
        stop = retry.pop("stop")
        found[start.line] = dict(buffer=buffer, target=target, parse_line=parts[first].line,
                                 error_stop_line=parts[first + stop].line,
                                 retry=dict(retry, guard_line=parts[first + 1].line,
                                            parse_line=parts[first + 9].line))
    return found


def _retry(lines: list[str], buf: str, status: str, target: str) -> dict[str, Any] | None:
    guard = re.fullmatch(rf"if\({status}/=0\.and\.(\w+%\w+)/=0\)then", lines[1])
    split = re.fullmatch(rf"callsplit_line\({buf},(\w+),(\w+)\)", lines[2])
    if not guard or not split:
        return None
    fields, count = split.groups()
    width = re.fullmatch(rf"if\({count}==(\d+)\)then", lines[3])
    loop = re.fullmatch(rf"do(\w+)=1,{count}", lines[5])
    if not width or not loop or lines[4] != f'{buf}=""':
        return None
    k = loop[1]
    if lines[6] != f'{buf}=trim({buf})//" "//trim({fields}({k}))':
        return None
    add = re.fullmatch(rf'if\({k}==(\d+)\){buf}=trim\({buf}\)//" ([0-9. +\-]+)"', lines[7])
    if not add or lines[8] != "enddo" or lines[9] != lines[0]:
        return None
    values = add[2].split()
    if (not 0 < int(add[1]) <= int(width[1]) or not values or
            not all(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", v) for v in values)):
        return None
    # Assignments restoring individual defaults do not consume further input.
    p = 10
    while p < len(lines) and re.fullmatch(re.escape(target) + r"%\w+=[+-]?[\d.]+", lines[p]):
        p += 1
    if (len(lines) <= p + 5 or lines[p:p + 3] != ["endif", "endif", f"if({status}/=0)then"]
            or not lines[p + 3].startswith("write(") or not lines[p + 4].startswith("errorstop")
            or lines[p + 5] != "endif"):
        return None
    return dict(when_nonzero=guard[1], width=int(width[1]), insert_after=int(add[1]),
                defaults=values, stop=p + 4)
