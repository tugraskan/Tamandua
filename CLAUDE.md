# Tamandua

**Read `docs/status.md` before anything else** — it is the one-page map of what
is current, what is measured, and what is open.

## What this is

A facts-only index of SWAT+ Fortran source -- procedures with locations, the
call graph, file I/O with unit numbers, variable assignments by field path,
loop headers with their index variables, derived types with the units and
meaning the source documents inline. Everything is static analysis; nothing is
written by a model.

Two deliveries over one implementation:

- `tamandua/mcp/server.py` -- 21 read-only tools
- `tamandua/index/` -- writes `SWATPLUS_INDEX.md` into a checkout,
  plus a pointer in each assistant's instruction file

`tamandua/output/reader.py` answers the one thing no index can: what
a run's numbers actually did.

`tamandua/index/investigate.py` is `investigate_source`, a 22nd tool offered only
with `swatplus-mcp --investigate`. It routes one question to the lookups above by
fixed rules, within a byte limit. A name it cannot settle returns candidates.

`tamandua/index/reads.py` is the reverse of `writers`: every statement that
reads a variable, with the kind of read (`uses`). The main program lives in
`main.f90.in`, a CMake template; `tamandua/index/programs.py` gets it scanned
and indexed as a procedure of kind `program`, where call paths start.

`tamandua/index/layouts.py` (`swatplus-layouts`) derives each input file's
column layout -- what SWAT+ reads, in order -- from the same facts, and the
links between files: which column names a row of another, from the `==`
searches SWAT+ makes (`Comparison`, with `Copy` for values copied first). A
link needs a search in the source; names that look alike are never enough.

`tamandua/index/operators.py` resolves operators on whole records
(`hrc_a / yrs`) to the function they call, by operand type and visible
interface; anything unsettled stays unresolved with its reason.
`operator_effects.py` says what that function does to each field, and
`operator_report.py` (`swatplus-operators`) reports the cases worth reading.

`tamandua/index/compare.py` (`swatplus-compare`) says what changed between two
facts files. Line numbers are evidence there, never identity; a section it
cannot compare is `null` with a reason, never empty. `dataset_check.py` asks
DataSelector's `check_inputs` about one dataset under both layouts.

`tamandua/index/output_columns.py` (`swatplus-columns`, tool `output_column`)
traces a printed output column to the `WRITE` item under it, by position from
the formats in `output_formats.py`. Names only check a match; a position the
source does not settle stays unresolved.

`swatplus-verify` (`tamandua/index/verify_cli.py`) holds four pilots over
`pinned.py`, which quotes source only when its fingerprint matches the facts:
`names.py` settles what a name stands for in a routine (imports, renames, hosts),
because a spelling is not a target; `claims.py` checks "A calls B here" and rechecks the citation later,
`switches.py` reports one switch, `follow.py` one parameter or pool across one
call. Anything they cannot settle is `uncertain` or a listed gap.

Building needs the parser in swatplus-reference-corpus; **serving does not**.
`swatplus-build` writes `swatplus-facts.json`, which the server answers from
with neither the parser nor a SWAT+ checkout present.

## Working here

```bash
export SWATPLUS_SOURCE=/path/to/swatplus
export SWATPLUS_REFERENCE_CORPUS=/path/to/swatplus-reference-corpus  # the parser
pip install -e ".[dev]"
python -m pytest -q          # 866 pass with source, parser, Ames + SWATPLUS_DATASELECTOR, 666/200 without
```

`swatplus-build` from inside a SWAT+ checkout writes the facts file and
nothing else; `--markdown` adds the greppable rendering and the instruction
pointers, for a tool that cannot run a server. A running server checks an
explicit source tree or `--facts` file before every request and refreshes only
after it changes. The package-bundled release snapshot remains static.

## Conventions

- **Facts only.** If a model wrote it, it does not go in the index. Only
  swatplus-reference-corpus's *schema scanner* is used; its 1,095 generated
  prose pages are deliberately unused. The same rule retired its predecessor's
  overlays, where an audit found ~1 in 5 AI-generated equation mappings
  pointed at the wrong routine.
- **Every claim carries its evidence.** A row without a file and line is not
  worth shipping.
- **Measure before concluding.** Findings live in `docs/*_experiment.md`, each
  with the script that produced them and its caveats. Where a later measurement
  overturned an earlier conclusion, the earlier write-up goes -- `docs/status.md`
  records what survived.
- Eight defects in this work were found by ordinary use and none by any harness.
  Prefer running the thing over reasoning about it.

## The chatbot

An earlier design -- router, retrieval, agent loop, answer assembly, model
providers, CLI and hosted web interfaces -- was removed on 2026-08-26 and
preserved at `222092d` in the archived predecessor repository
(https://github.com/tugraskan/SWATPLUS-TACI). It is meant to be revisited, but it
is **not** the current focus: do not reason about this repo as though that
system were still part of it.
