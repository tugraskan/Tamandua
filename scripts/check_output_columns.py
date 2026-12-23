"""Check predicted character positions against what a compiler prints.

    python scripts/check_output_columns.py --facts swatplus-facts.json --work build/columns-gfortran

For every output table in the facts, writes a small Fortran program that prints
its header and each data row with the same format and the same kinds of value,
compiles and runs it, and compares the printed characters with the positions
``swatplus-columns`` predicts. Each value printed is its own number in the row,
so a value found in the wrong place is seen. It first counts the answers over
every output file, and lists each label that names another item. No SWAT+ code is compiled and no
SWAT+ source is needed. Needs gfortran, or another compiler with ``--compiler``.
"""

from __future__ import annotations

import argparse
import collections
import subprocess
from pathlib import Path

from tamandua.index.layouts_cli import _load
from tamandua.index.output_columns import list_output_columns, output_table


def quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def value(item, number: int) -> tuple[str, str]:
    """A Fortran expression of the item's type, and the text to look for."""
    if item.character:
        length = item.length or 4
        text = item.text if item.text is not None else f"v{number}"[:length].ljust(length)
        return quote(text), text.strip()
    if (item.vartype or "").lower().startswith("integer"):
        return str(number), str(number)
    return f"{number}.0", str(number)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--facts", type=Path, default=None)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--compiler", default="gfortran")
    args = parser.parse_args()
    index = _load(args.facts)

    files, columns, conflicts = collections.Counter(), collections.Counter(), []
    for file in sorted(name for name, uses in index.io_by_file.items() if any(use.op == "write" for use in uses)):
        listed = list_output_columns(index, file)
        files["read as a table" if listed["status"] == "listed" else "not read as a table"] += 1
        for table in listed.get("tables", ()) if listed["status"] == "listed" else ():
            for row in table["columns"]:
                columns[row["status"]] += 1
                if row["status"] == "label_conflict":
                    conflicts.append((file, row["position"], row["label"], *row["items"]))
    print(f"files      {dict(files)}")
    print(f"columns    {dict(columns)}")
    for item in conflicts:
        print("CONFLICT", *item)

    cases = {}
    skipped = collections.Counter()
    for file in sorted(index.io_by_file):
        table = output_table(index, file)
        if table is None or table.problem:
            continue
        for row in [*(t.header for t in table.tables), *table.data]:
            if row.items and row.items[0].written == "format text":
                skipped["header held by a format"] += 1
                continue
            if row.certain < len(row.items):
                skipped["row not fully placed"] += 1
                continue
            if any(not item.character and not item.vartype for item in row.items):
                skipped["row with an expression, whose type the facts do not give"] += 1
                continue
            made = [value(item, number) for number, item in enumerate(row.items, 1)]
            key = (row.format.text, tuple(text for text, _ in made))
            cases.setdefault(key, (row, made, file))

    routines, calls = [], []
    for number, ((text, values), _) in enumerate(cases.items()):
        lines, line = [], ""
        for part in values:
            line += part + ", "
            if len(line) > 90:
                lines.append(line)
                line = ""
        listed = " &\n    ".join([*lines, line] if line else lines).rstrip().rstrip("&").rstrip().rstrip(",")
        chosen = "*" if text == "*" else quote(text)
        if len(chosen) > 120:
            chosen = "&\n    &".join(chosen[at:at + 100] for at in range(0, len(chosen), 100))
        routines.append(f"subroutine s{number}\n  integer :: ios\n  write (10,{chosen},iostat=ios) &\n    {listed}\n  if (ios /= 0) write (10,'(a)') '@@failed'\nend subroutine\n")
        calls.append(f"  call s{number}\n  write (10,'(a)') '@@'\n")
    args.work.mkdir(parents=True, exist_ok=True)
    program = args.work / "rows.f90"
    program.write_text("program rows\n  open (10, file='rows.txt', recl=30000)\n" + "".join(calls)
                       + "end program\n" + "".join(routines), encoding="utf-8")
    exe = args.work / "rows.exe"
    subprocess.run([args.compiler, "-O0", "-w", *(["-ffree-line-length-none"] if "gfortran" in args.compiler else []),
                    "-o", exe.name, program.name], cwd=args.work, check=True)
    subprocess.run([str(exe.resolve())], cwd=args.work, check=True, timeout=60)
    printed = (args.work / "rows.txt").read_text(encoding="utf-8").split("@@\n")

    agree, wrong = collections.Counter(), []
    for output, (row, made, file) in zip(printed, cases.values()):
        line = output.split("\n")[0]
        problems = []
        if "@@failed" in output:
            problems.append("the compiler's library refused the format for these types")
        elif output.count("\n") != 1:
            problems.append(f"printed {output.count(chr(10))} lines")
        delimiter = row.placement.delimiter
        fields = line.split(delimiter) if delimiter else None
        if fields is not None and len(fields) != len(made):
            problems.append(f"{len(fields)} fields for {len(made)} values")
        elif delimiter is None and row.fixed and row.line() is not None and row.line().rstrip() != line.rstrip():
            problems.append("the header text differs")
        for number, (cell, (_, want)) in enumerate(zip(row.placement.cells, made)):
            if fields is not None:
                found = fields[number].strip() if number < len(fields) else None
            elif cell.start is None or cell.end is None:
                agree["values with no predicted position"] += 1
                continue
            else:
                found = line[cell.start - 1:cell.end].strip()
            same = found == want
            if not same and found and want.isdigit():
                try:
                    same = float(found) == float(want)
                except ValueError:
                    same = False
            if same or (found is not None and row.items[number].character and want.startswith(found) and
                        cell.end is not None and cell.start is not None and cell.end - cell.start + 1 < len(want)):
                agree["values where predicted"] += 1
            else:
                problems.append(f"value {number + 1}: wanted {want!r}, found {found!r}")
        agree["rows that agree" if not problems else "rows that differ"] += 1
        if problems:
            wrong.append((file, row.at, row.format.text, problems[:3]))
    print(f"compiler   {args.compiler}")
    print(f"rows       {len(cases)} distinct, from {index.provenance.source_describe}")
    for name, count in [*sorted(agree.items()), *sorted(skipped.items())]:
        print(f"{count:7}  {name}")
    for item in wrong[:40]:
        print("DIFFERS", *item)
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
