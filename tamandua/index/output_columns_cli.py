"""Command line for ``swatplus-columns``.

Traces a printed output column to the Fortran ``WRITE`` item that fills it:

    swatplus-columns hru_nb_day.txt --column denit
    swatplus-columns basin_sd_chamorph_aa.txt --column deg_btm --position 23
    swatplus-columns hru_nb_day.txt                       # every column
    swatplus-columns hru_nb_day.txt --column denit --check run/hru_nb_day.txt

The answer is JSON, from a facts file (default: the snapshot bundled with the
package), so it needs neither the parser nor a SWAT+ checkout. ``--check``
compares the top of an actual file with what the source prints and reports it
under ``measured``; the file is only read. Exit status 1 means the facts hold
nothing for that file or label. An ambiguous or unresolved column is an answer
and exits 0.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tamandua.index.build import IndexError_
from tamandua.index.layouts_cli import _load
from tamandua.index.output_columns import NOT_FOUND, output_column


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="swatplus-columns", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", help="output file name as SWAT+ writes it, e.g. hru_nb_day.txt")
    parser.add_argument("--column", default="", help="label as printed, e.g. denit (default: list every column)")
    parser.add_argument("--position", type=int, default=None,
                        help="header column counted from 1, to choose among repeated labels")
    parser.add_argument("--check", type=Path, default=None, metavar="PATH",
                        help="compare this actual output file with what the source prints")
    parser.add_argument("--facts", type=Path, default=None,
                        help="facts file from swatplus-build (default: the snapshot bundled with this package)")
    parser.add_argument("--out", type=Path, default=None, help="write the JSON here (default: standard output)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        answer = output_column(_load(args.facts), args.file, args.column, args.position, args.check)
    except (IndexError_, OSError, ValueError) as exc:
        parser.exit(2, f"error: {exc}\n")
    text = json.dumps(answer, indent=1) + "\n"
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8", newline="\n")
    return 1 if answer["status"] == NOT_FOUND else 0


if __name__ == "__main__":
    raise SystemExit(main())
