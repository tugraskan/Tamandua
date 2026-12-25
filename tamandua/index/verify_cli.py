"""Command line for ``swatplus-verify``: bounded checks against pinned source.

    swatplus-verify call hru_control et_pot hru_control.f90:297 --source swatplus
    swatplus-verify recheck citation.json --facts new/swatplus-facts.json --source new/swatplus
    swatplus-verify switch bsn_cc%pet --source swatplus
    swatplus-verify audit --source swatplus --format text
    swatplus-verify audit pet --detail --at et_pot.f90:115 --source swatplus
    swatplus-verify follow pl_fert --dummy frt_kg --source swatplus
    swatplus-verify follow nut_nminrl --variable soil1%mn%no3 --budget hnb_d --source swatplus

The answer is JSON; ``audit`` can also give text. ``--source`` is the checkout the facts were built from
(default facts: the snapshot bundled with the package); lines are read from it
only when its fingerprint matches. Nothing is run and nothing is written except
``--out``. Exit status 0 means there is an answer, ``uncertain`` included: read
``status``. 2 means the request itself was wrong.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from tamandua.index.build import IndexError_, SourceIndex
from tamandua.index.claims import check_call, recheck_call
from tamandua.index.follow import SECTIONS as FOLLOW_SECTIONS, follow_call
from tamandua.index.layouts_cli import _load
from tamandua.index.pinned import DEFAULT_LIMIT
from tamandua.index.switch_audit import (
    DEFAULT_RECORD, DETAIL_SECTIONS, INVENTORY_SECTIONS, as_text, switch_audit, switch_detail,
)
from tamandua.index.switches import DEFAULT_SWITCH, SECTIONS as SWITCH_SECTIONS, switch_report

#: Added by ``--guidance``. Advice to a client; it changes no default.
GUIDANCE = [
    "Ask for one section with --section and a small --limit; `counts` still gives the total of every other section.",
    "Follow next_offset only while the omitted rows could change the answer. Say how many you left out.",
    "Two answers with the same `pin` describe the same source, so evidence from the first can be reused as it stands.",
    "When source_fingerprint, parser_commit or index_format differs, recheck the citation instead of reusing it.",
    "Keep source_lines and the citation with any summary. A summary is not evidence.",
    "Reuse a `supported` answer only for the claim it checked. `uncertain` is not a weak yes.",
]


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--source", type=Path, default=None, help="SWAT+ checkout the facts were built from")
    common.add_argument("--facts", type=Path, default=None, help="facts file from swatplus-build (default: bundled)")
    common.add_argument("--out", type=Path, default=None, help="write the JSON here (default: standard output)")
    common.add_argument("--guidance", action="store_true", help="add advice on asking for less and reusing evidence")

    def paging(names: tuple[str, ...]) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--section", default="", choices=("", *names), help="only this section's rows")
        parser.add_argument("--offset", type=int, default=0, help="first row, with --section")
        parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="rows per section")
        return parser

    parser = argparse.ArgumentParser(prog="swatplus-verify", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    call = commands.add_parser("call", parents=[common], help="does CALLER call CALLEE at FILE:LINE?")
    call.add_argument("caller")
    call.add_argument("callee")
    call.add_argument("at", metavar="file:line")
    recheck = commands.add_parser("recheck", parents=[common], help="find a citation in another revision")
    recheck.add_argument("citation", type=Path, help="a citation, or the whole answer `call` or `recheck` gave")
    switch = commands.add_parser("switch", parents=[common, paging(SWITCH_SECTIONS)],
                                 help="default, documented options and tests of a switch")
    switch.add_argument("variable", nargs="?", default=DEFAULT_SWITCH)
    switch.add_argument("--module", default="", help="defining module for a switch with multiple declarations")
    audit = commands.add_parser("audit", parents=[common, paging((*INVENTORY_SECTIONS, *DETAIL_SECTIONS))],
                                help="every switch of a control record, or one of them branch by branch")
    audit.add_argument("switches", nargs="*", metavar="switch", help="only these, e.g. pet or bsn_cc%%pet (default: all)")
    audit.add_argument("--detail", action="store_true", help="branches of one switch and the statements they hold")
    audit.add_argument("--at", default="", metavar="file:line", help="with --detail, only the construct or branch here")
    audit.add_argument("--record", default=DEFAULT_RECORD, help="control record to audit (default: %(default)s)")
    audit.add_argument("--module", default="", help="defining module, when several declare the record")
    audit.add_argument("--format", default="json", choices=("json", "text"))
    follow = commands.add_parser("follow", parents=[common, paging(FOLLOW_SECTIONS)],
                                 help="one parameter or pool across one call")
    follow.add_argument("callee")
    which = follow.add_mutually_exclusive_group(required=True)
    which.add_argument("--dummy", default="", help="an argument of CALLEE: what does each caller pass?")
    which.add_argument("--variable", default="", help="a variable of the callers, passed or shared")
    follow.add_argument("--caller", default="", help="only calls made by this procedure")
    follow.add_argument("--budget", action="append", default=[], metavar="PATH",
                        help="budget variable to set beside the pool, e.g. hnb_d (repeatable)")
    return parser


def _quoted(text: str) -> str:
    return text if re.fullmatch(r"[\w./:%=+-]+", text) else f'"{text}"'


def _audit(args: argparse.Namespace, index: SourceIndex) -> dict[str, Any]:
    # Forward slashes work in every shell on Windows; a backslash does not.
    given = [word for name, path in (("--source", args.source), ("--facts", args.facts)) if path
             for word in (name, path.as_posix())] + (["--format", args.format] if args.format != "json" else [])

    def command(*words: str) -> str:
        return " ".join(map(_quoted, ("swatplus-verify", "audit", *words, *given)))

    options = {"record": args.record, "module": args.module, "section": args.section, "offset": args.offset,
               "limit": args.limit, "command": command}
    if not args.detail:
        if args.at:
            raise ValueError("--at needs --detail")
        return switch_audit(index, args.source, args.switches, **options)
    if len(args.switches) != 1:
        raise ValueError("--detail takes exactly one switch")
    return switch_detail(index, args.source, args.switches[0], at=args.at, **options)


def _answer(args: argparse.Namespace) -> dict[str, Any]:
    index = _load(args.facts)
    if args.command == "call":
        return check_call(index, args.source, args.caller, args.callee, args.at)
    if args.command == "recheck":
        cited = json.loads(args.citation.read_text(encoding="utf-8"))
        if isinstance(cited, dict) and "status" in cited:
            if "citation" not in cited:
                raise ValueError(f"{args.citation} is an answer without a citation (status: {cited['status']})")
            cited = cited["citation"]
        return recheck_call(cited, index, args.source)
    page = {"section": args.section, "offset": args.offset, "limit": args.limit}
    if args.command == "audit":
        return _audit(args, index)
    if args.command == "switch":
        return switch_report(index, args.source, args.variable, module=args.module, **page)
    return follow_call(index, args.source, args.callee, dummy=args.dummy, variable=args.variable, caller=args.caller,
                       budgets=tuple(args.budget), **page)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        answer = _answer(args)
        if args.guidance:
            answer["guidance"] = GUIDANCE
        text = as_text(answer) if getattr(args, "format", "json") == "text" else json.dumps(answer, indent=1) + "\n"
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8", newline="\n")
    except (IndexError_, OSError, ValueError) as exc:
        parser.exit(2, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
