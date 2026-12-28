"""Check which actual rows the file check reads, and which damaged ones it refuses.

    python scripts/check_output_rows.py --facts swatplus-facts.json --work build/rows-gfortran

Prints every checkable data row in the facts with gfortran, using its own
format and plausible values, and gives each to ``read_row``. Then it damages
each row (shifted, cut, padded, a field lost or doubled, a malformed number)
and counts what is still read. No SWAT+ code is compiled. Damage that leaves a
line the format could have printed is read, and is listed by kind. Exit status
1 means a shifted row or a malformed number was read.
"""

from __future__ import annotations

import argparse
import collections
import subprocess
from pathlib import Path

from tamandua.index.layouts_cli import _load
from tamandua.index.output_columns import output_table
from tamandua.index.output_formats import read_row

WORDS = ["hru0001", "NW FIELD", "", "corn_soy a b"]
REALS = ["0.", "8.25", "-22.375", "0.0123", "1234.5", "-0.5", "1.5e-12", "99999.9"]
INTEGERS = ["1", "12", "31", "0", "7"]


def quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def damaged(line: str, row):
    """``(kind, line)`` for each way of spoiling one row."""
    size = len(line)
    if row.placement.delimiter:
        fields = line.split(row.placement.delimiter)
        for n, item in enumerate(row.items):
            before, after = fields[:n], fields[n + 1:]
            yield "field lost", ",".join(before + after)
            yield "field lost, row padded", ",".join([*before, *after, ""])
            yield "field doubled, row cut", ",".join((fields[:n + 1] + fields[n:])[:len(fields)])
            if not item.character:
                for text in ("", "*****", "BAD", "1.2.3", "1.5E+", "0.1E+999"):
                    yield "malformed number", ",".join([*before, text, *after])
        return
    for by in range(1, 41):
        for text in (" " * by + line, (" " * by + line)[:size], line[by:], line[by:].ljust(size)):
            yield "row shifted", text
    for item, cell in zip(row.items, row.placement.cells):
        start, end = cell.start - 1, cell.end
        yield "field lost, row padded", (line[:start] + line[end:]).ljust(size)
        yield "field doubled, row cut", (line[:end] + line[start:])[:size]
        if not item.character:
            for text in ("", "*" * (end - start), "x", "1.2.3", "1.5E+", "NaNx"):
                yield "malformed number", line[:start] + text.rjust(end - start)[:end - start] + line[end:]
            kind = "integer" if item.vartype.lower().startswith("integer") else "real"
            yield f"last digit of {kind} lost", line[:start] + " " + line[start:end - 1] + line[end:]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--facts", type=Path, default=None)
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    index = _load(args.facts)
    cases, skipped = {}, collections.Counter()
    for file in sorted(index.io_by_file):
        table = output_table(index, file)
        for row in table.data if table is not None and not table.problem else ():
            if row.certain < len(row.items) or row.format.text == "*":
                skipped["not wholly placed, or list-directed"] += 1
                continue
            if any(not item.character and not item.vartype for item in row.items):
                skipped["an expression, whose type the facts do not give"] += 1
                continue
            made = []
            for n, item in enumerate(row.items):
                if item.character:
                    length = item.length or 8
                    made.append(quote((WORDS[n % 4] if item.text is None else item.text)[:length].ljust(length)))
                else:
                    pool = INTEGERS if item.vartype.lower().startswith("integer") else REALS
                    made.append(pool[n % len(pool)])
            cases.setdefault((row.format.text, tuple(made)), (row, file))
    source = ["program rows\nopen (10, file='rows.txt', recl=30000)", *(f"call s{n}" for n in range(len(cases))),
              "end program"]
    for n, (format_, made) in enumerate(cases):
        text = quote(format_)
        text = "&\n&".join(text[at:at + 100] for at in range(0, len(text), 100))
        source.append(f"subroutine s{n}\nwrite (10,{text}) &\n" + ", &\n".join(made) + "\nend subroutine")
    args.work.mkdir(parents=True, exist_ok=True)
    (args.work / "rows.f90").write_text("\n".join(source) + "\n", encoding="utf-8")
    subprocess.run(["gfortran", "-O0", "-w", "-ffree-line-length-none", "rows.f90", "-o", "rows.exe"],
                   cwd=args.work, check=True)
    subprocess.run([str((args.work / "rows.exe").resolve())], cwd=args.work, check=True, timeout=60)
    lines = (args.work / "rows.txt").read_bytes().decode("latin-1").replace("\r\n", "\n").split("\n")[:-1]
    if len(lines) != len(cases):
        raise SystemExit(f"{len(lines)} lines printed for {len(cases)} rows")
    counts, refused = collections.Counter(), []
    for line, (row, file) in zip(lines, cases.values()):
        kind = "delimited" if row.placement.delimiter else "fixed-width"
        values = [item.value for item in row.items]
        problem = read_row(line, row.placement, values)[1]
        counts[kind, "as printed", "refused" if problem else "read"] += 1
        if problem:
            refused.append((file, row.at, problem))
            continue
        for how, text in damaged(line, row):
            if text != line:
                counts[kind, how, "refused" if read_row(text, row.placement, values)[1] else "read"] += 1
    print(f"{len(cases)} distinct rows from {index.provenance.source_describe}; not checked: {dict(skipped)}")
    for (kind, how, result), count in sorted(counts.items()):
        print(f"{count:7}  {kind:12} {how:28} {result}")
    for item in refused:
        print("REFUSED AS PRINTED", *item)
    return int(any(counts[kind, how, "read"] for kind in ("delimited", "fixed-width")
                   for how in ("row shifted", "malformed number")))


if __name__ == "__main__":
    raise SystemExit(main())
