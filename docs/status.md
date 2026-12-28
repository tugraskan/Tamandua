# Where Tamandua stands

The one-page map. Read this before anything else in `docs/`.

Last updated 2026-12-28 (assignments with brackets inside a subscript in `writers`,
facts format 12, bundled 62.0.0 snapshot rebuilt; faster output tracing). Previously
updated 2026-12-24 (guarded internal reads, facts format 11,
layout format 3, bundled 62.0.0 snapshot rebuilt). Previously updated 2026-12-23 (`swatplus-verify`, four verification pilots, no format
change). Previously updated 2026-12-22 (`output_column`, a printed column traced to its
`WRITE` item, format 10; bundled snapshot rebuilt). Earlier the same day:
`swatplus-compare`, what changed between two versions, no format change; operators on whole records resolved to
the functions they call, `record_operators`, format 9; bundled snapshot
rebuilt. Previously
updated 2026-12-21 (one-line `if` assignments in `writers`, format 7;
`context_at`, `trace_variable`, `batch` and optional summaries, format 8;
bundled snapshot rebuilt). Previously updated 2026-10-13 (the main program indexed from `main.f90.in`, call
sites kept, and where each value is read -- the `uses` tool; format 6, RHS
format 2; bundled snapshot rebuilt). Previously updated 2026-09-29
(input-file links derived from the comparisons SWAT+ makes, format 5; two
layout fixes; input-file layouts derived from the facts; parser pin bumped to
`110c2a2` for a field-doc attribution fix).

---

## What this is

A **facts-only index of SWAT+ Fortran source**, delivered two ways: a 21-tool
MCP server, and a generated file in the checkout. Both answer the same
questions — which routine reads this file, what calls this, what assigns this
variable, where its value is used, what loops are here, where do I set a
breakpoint — from static analysis, with nothing written by a model.

The point is to make **whatever assistant a developer already uses** cheaper
and more accurate on SWAT+, not to be an assistant.

## Measured

| | |
|---|---|
| Full-tree build | **3.199 s**, 4,547,355 bytes, 734 procedures and 510 derived types (SWAT+ 62.0.0) |
| Staleness check | **14 ms** — hashes the working tree, so uncommitted edits count |
| Live reload | one running process picked up a replaced facts file on its next request |
| Frozen source navigation | **12/12**, including `aquifer.aqu` → `aqu_read` |
| Output reader vs. independent `awk` | exact match on real Ames data |
| Tests | real-source gate **866 pass, 0 skipped**, with `SWATPLUS_DATASELECTOR` naming a DataSelector `dist/mcp-server.js` as well (one test skips without it); **666 passed, 200 skipped** with none of them. Both measured 2026-12-24 at format 11, on the pinned tree, and include `tests/test_ant_harness.py`. The format-6 code gave 374 and 330/44 on 2026-10-13. |
| | The format-6 counts exclude `tests/test_ant_harness.py`; see the httpx note below. |
| Output rows laid out vs gfortran 12.2 | **288 of 288 agree** on 62.0.0, 335 of 335 on dev; 100 and 96 rows not compared |
| Record operators vs gfortran 12.2 | **1,063 of 1,063 agree**, by file, statement and function |
| Full-tree build | **5.8 s** on this runner, 734 procedures and 510 derived types (SWAT+ 62.0.0), unchanged by the parser swap |
| Loop recovery vs the parser | **2,833 of 2,833 agree**, none invented; 19 remaining are gwflow_pond.f90, still unresolved by design |
| Assignment targets vs the parser | its pattern misses targets with nested brackets, and labelled assignments: **70 on dev, 63 on 62.0.0**, added at build time since format 12 |

`index_experiment.md` and `output_reader_experiment.md` carry the method and
the caveats for these. Neither came across in the fork; both are in the
archived repository (see "Where the findings are").

## One short reply per question (opt-in, 2026-12-24)

`swatplus-mcp --investigate` adds `investigate_source`. It routes a question or
one exact name to the existing lookups by fixed rules, groups the sites with
their conditions, and pages the rest. Replies stay under 8,000 bytes. Ambiguous
and unknown names return candidates or a gap, never a choice. Without the flag
the 21 tools, instructions and replies are unchanged, and no format changed.

It is larger than one simple lookup, and paging everything costs more than an
exhaustive call. **No model has been tested with it.** Method, sizes and limits:
[`investigate_experiment.md`](investigate_experiment.md).

## Checking a claim against pinned source (pilots, 2026-12-23)

`swatplus-verify` answers four narrow questions and quotes lines only from a
checkout whose fingerprint matches the facts. `call` checks "A calls B here":
all 2,344 indexed calls on 62.0.0 are supported at their line. `recheck` finds a
citation in another revision: on dev `5ed5c9b`, 1,196 are unchanged, 1,063 moved,
10 changed, 17 missing and 58 uncertain. `switch` finds that `bsn_cc%pet` is
tested for 3, which its option list does not mention. `follow` takes one
parameter or pool across one call and pairs its updates with a budget's.

It reads existing facts, so no format changed. No MCP tool or default changed.
**Nothing was run**: configured values, executed branches and balances are left
to DataSelector and Investigator, and a pool and budget pair is a candidate, not
a finding.

An independent review found three false answers that came from matching names by
spelling. `names.py` now resolves imports, renames, hosts and declarations first,
and says `uncertain` where they do not settle it. The counts above did not change.
An independent recheck cleared all three findings on 23 December 2026.
See [the verification pilots](verification_pilots_experiment.md) for the checks and limits.

## Assignments the parser's pattern misses (format 12, 2026-12-28)

The pinned parser matches one level of brackets in an assignment target. So
`gw_chan_info(channel)%cells(gw_chan_info(channel)%ncon) = ...` had no writer, and
nothing said so. The build now reads every statement again with its own
bracket-matching reader and adds what is missing. It added 70 writers on dev
`b47b6ff` (23,043 to 23,113) and 63 on 62.0.0 (22,511 to 22,574). Six on each are
labelled assignments (`10 upion1 = ...`), the rest have nested brackets. None was
removed or listed twice, and no other section of the facts changed.

**Facts of format 11 and older must be rebuilt** with `swatplus-build`, base facts
and sidecar together. `--check` calls them stale. They still load: `writers` then
carries a `coverage_note`, `trace_variable` a note, `swatplus-verify` an
`old_facts` gap, and `swatplus-compare` marks writers `partial`. Output tracing
refuses them, because a missing writer there could make a false `proven`.
Still not in `writers`: the action of a one-line `WHERE` or `FORALL`.

## Buffered plant inputs (format 11, 2026-12-24)

On SWAT+ dev `b47b6ff`, `plant_parm_read.f90` reads one line at 67 and parses
58 fields at 73. A failed parse with nonzero `bsn_cc%nam1` can retry exactly
55 fields at 87. It inserts three values of 0.12 after field 53. A remaining
error stops the reader at 102. The optional `buffered` object in the main
record preserves those sites and the retry rule even with base facts alone.
The matcher requires the ordered read, split, rebuild, retry and stop sequence.
It does not interpret arbitrary string transformations or simulate assignments
made after the parse. A mismatched expansion leaves the record incomplete.

## Where a printed column comes from (format 10, 2026-12-22)

`output_column` (`swatplus-columns`) answers which `WRITE` item fills a printed
column: `denit` in `hru_nb_day.txt` is `hnb_d%denit`, written at
`hru_output.f90:75` under the format at line 342. Labels and values are joined
by position, from the header record's default text and each row's `FORMAT`;
names only check the match. The unit the file prints is kept apart from the unit
the source comment gives.

On 62.0.0, 469 of 730 written files read as tables: 12,848 columns resolve, 219
are ambiguous, 126 carry a label that names another item, and 1,788 stay
unresolved with a reason. `orgn` in the aquifer files is printed over
`aqu_d%cbn`. **None of those labels was confirmed with a run.** `--check`
compares the top of an actual file and reports it as measured. It passes over a
units row only when it is the expected one, and gives a first value only when the
whole data row fits the format; otherwise it says why not.

The base facts gain one optional `output` section (+1.6%): each write's format,
unit numbers opened as two files, and type names declared twice. Every other
section is unchanged, format 9 facts still load, and 0.6.0 code still reads the
new file. Not tried with Intel ifx. Method, examples and limits:
`output_columns_experiment.md`.

## What changed between two versions (2026-12-22)

`swatplus-compare` compares two facts files: input columns, defaults and links,
then assignments, conditions and operator effects. From 62.0.0 to dev
`5ed5c9b`, 23 input files changed and 33 only moved. 8,142 assignments have the
same text on another line: 7,238 under the same conditions and loops, 586 under
changed ones, 318 not determined. With a dataset it asks DataSelector's `check_inputs` twice and counts
the rows each change touches. On Ames that finds `parameters.bsn`, which both
versions accept while two of its values now fill other variables.

It reads existing facts, so no format changed and nothing was rebuilt. Nothing
was run: downstream uses are labelled `predicted, unverified`. No MCP tool
exposes it, because the dataset check starts a program. Two supporting edits:
`mcp/client.py` now enforces its timeout, reads UTF-8 and keeps a tool's
structured result; `operator_effects.py` computes a prefix list once instead of
per key, with identical output. Method, findings and limits:
`version_comparison_experiment.md`.

## Operators on whole records (format 9, 2026-12-22)

`hrc_a(j) = hrc_a(j) / time%yrs_prt` calls `carbon_residue_gl_div`, and
`callers` answered none. SWAT+ 62.0.0 has 89 such functions and 1,063 uses.
`operators.py` resolves each by operand type, kind and rank over the interfaces
visible at the statement, and leaves the rest unresolved with a reason. On the
release all 1,063 resolve, and gfortran compiles the same calls.

- `callers` and `callees` gain `operator_*` fields beside the ordinary calls;
  `writers` and `trace_variable` name the function on the statement.
- `record_operators`, the 20th tool, gives the function field by field.
- `swatplus-operators` is the offline report. Across the release it finds 50
  function and field cases: 22 to review, 15 explained, 13 undecided. **None is a
  confirmed model error**; nothing was run.

The base facts gain one optional `operators` section (+5.6%). Every other
section is unchanged. Format 8 facts still load and say operators are not
indexed, and 0.6.0 code still reads the new file. Method, findings and limits:
`record_operators_experiment.md`.

## The main program, and where a value is read (format 6, 2026-10-13)

Two gaps found by use. `callers("lsu_read_elements")` answered none, although
`main.f90.in:69` calls it: SWAT+ keeps `program main` in a CMake template the
scanner never listed (its suffix is `.in`), and for a `program` unit the
scanner keeps only calls and control flow. And documentation review asks of an
input whether it is used at all and as what, which `writers` -- what *assigns*
a variable -- cannot say.

- **The main program is a procedure.** Every enumeration of the tree takes a
  Fortran suffix followed by `.in` (`is_fortran_source`), so `main.f90.in` is
  scanned and fingerprinted; `program_scanner` gives the scanner the program
  spelled as a subroutine (line numbers unchanged) and marks it
  `kind = "program"`. Call paths walk from programs first. Each procedure
  keeps `called_at`, so `callers` answers `main.f90.in:69 (main)`.
- **`uses`**, the reverse of `writers`: every read of a variable, under any
  parent (`bmp_sed`) or one path (`hru%lumv%bmp_sed`), each with its kind --
  assignment, copy, condition, loop bounds, call or function argument, output,
  I/O control, index, allocate -- and the statement. A copy (`a%x = b%x`) is
  marked as one, so "only ever copied" is visible. Declarations, the `read`
  that fills a value, and comments are not reads.
- **`writers` keeps the statement for every assignment**, plain variables and
  arrays too: `sedyld(j) = sedyld(j) * (1. - hru(j)%lumv%bmp_sed)` was missing.

| On 62.0.0 (`de210d6`, parser `110c2a2`) | |
|---|---|
| Procedures | **735**: 624 subroutines, 110 functions, `main` (`main.f90.in:1-178`) |
| Call paths gained | **51** procedures, none lost |
| I/O resolved | 10 writes to unit 9003, `unit_9003` before, now `simulation.out` -- the `open` is in `main` |
| Reads | **99,918** over 9,230 paths, from 34,711 statements |
| Recall | 61,263 of 62,215 `%component` references read, assigned or filled; the rest allocated, deallocated, one-line `if` targets, an `inquire` answer |
| Base facts cost | **+85,243 bytes, +1.13%** |
| Sidecar | 1.38 MB -> **9.87 MB** (1.22 MB gzipped): assignments 2.68, reads 4.67, statements 2.52 |
| Build, 62.0.1, one machine | 4.77 s -> **6.68 s** |

On 62.0.1 the motivating questions answer as they should: `bmp_sed` is used
at `smp_bmpfixed.f90:46` as a fraction and copied at
`structure_set_parms.f90:103`; `bmp_bac` is only ever copied
(`structure_set_parms.f90:108`) into a field nothing reads; `frsw_gro` and
`inject_dep` are read from `plants.plt` and `chem_app.ops` and never used.

**The format change** follows formats 3 to 5. `INDEX_FORMAT_VERSION` and
`SNAPSHOT_FORMAT` are `6`; `RHS_FORMAT` is `2`, and reads live in the sidecar
beside the statements, so consumers of the base facts pay 1%. Format 5 facts
and a format-1 sidecar still load -- and then `uses` says the facts carry no
reads rather than answering "none". Two bundled-file tests assert the shipped
pair has the program and the reads. The rebuild changed nothing else: types,
module variables, comparisons, warnings and every earlier assignment statement
are identical, and a second rebuild was byte-identical apart from
`generated_at`. The 260 input-file layouts of 62.0.1 are unchanged.

Method, the kinds in full, the recall audit and the caveats -- a structure
read whole is filed under the structure, a pointer under the pointer, a call
argument may be `intent(out)` -- are in `reads_experiment.md`, with
`scripts/measure_reads.py`.

## Input-file links (format 5, 2026-09-29)

SWAT+ never declares that a column of one input file names a row of another;
it searches at run time, `if (hru_db(i)%dbsc%land_use_mgt == lum(ilum)%name)`
inside `do ilum`. The index now keeps each such test as a fact, and
`tamandua/index/layouts.py` derives the links from them: every layout column
carries `references` (target file, column, its position, and the
`file.f90:line` evidence), and `swatplus-layouts --links` lists every link and
every comparison that shows none, with why. So `hru-data.hru`'s
`land_use_mgt` → `landuse.lum` `name`, evidence `hru_read.f90:71`. Nothing is
matched by name, and the dataselector's static links are a comparison only.

| On 62.0.0 (`de210d6`, parser `110c2a2`) | |
|---|---|
| Comparisons stored | **389** in `if`/`else if` conditions, plus **122** restated at a call to the routine that makes them |
| Copies stored | **277**, the assignments that carry a column's value to a comparison |
| Links | **162**, from 159 comparison sites; 20 through `search()`, 18 through a copy |
| Grep baseline, `if (x == a(i)%name)` | **105 of 113** sites become links; the 8 others are `d_tbl` (a pointer at four tables), a value never read from a file, and a loop over one table's conditions |
| File pairs shared with the editor schema | **75** (Tamandua 160, editor 185); same column on 73 |
| Snapshot cost | **+150,941 bytes, +2.04%** |

The two column disagreements favour the source: the editor makes
`landuse.lum`'s `urb_ro` a key to `urban.urb` although SWAT+ only switches on
it, and says `channel-lte.cha`'s `nut` names `sed_nut.cha`'s rows where
`sd_channel_read.f90:282` searches them with `hydc`. Of the pairs only the
editor has, 98 of 110 involve a table SWAT+ never reads under that name; in
the 12 others SWAT+ 62.0.0 does not search (the `initial.aqu` org-min lookup
is commented out) or links by index or row position, which is not covered.
Of the pairs only Tamandua has, 72 of 86 involve a file the editor has no
table for (36 of them the four decision tables under their own names) and 14
are the `management.sch` operation columns and `constituents.cs`, which the
editor stores as free text.

Three variants needed more than the plain pattern, and each is a static fact:
a search made in a called routine on its dummy arguments (`search`, how every
`.con` file reaches `weather-sta.cli`) is restated at each call with the
actual arguments; a value copied before it is compared (`mgt =
sched(isched)%mgt_ops(...)`) is followed when every assignment to it is a copy
from one column; and a local matches only the nearest read before the test.

**The format change** follows formats 3 and 4: `INDEX_FORMAT_VERSION` and
`SNAPSHOT_FORMAT` are `5`, format 4 and older still load with no comparisons,
no copies and so no links, and `test_the_bundled_snapshot_carries_comparisons`
asserts the shipped file really has them. The rebuild changed only the two new
sections, the format counters, `generated_at`, and one I/O row (below); the
RHS sidecar is byte-identical, and a second rebuild was identical apart from
`generated_at`. `LAYOUT_FORMAT` is `2`.

**Two layout defects** turned up following links to columns that were not
there, both found by use, not by a harness. A name read once per row --
`read (107,*) pest_soil_ini(ipesti)%name` inside `do ipesti` -- was taken for
preamble, which set `data_starts_after` one line too deep in seven files and
left six (`pcp.cli`, `tmp.cli`, `slr.cli`, `hmd.cli`, `wnd.cli`, `pet.cli`)
with no layout at all. And `read_mgtops` reads `management.sch`'s operation
lines on a unit its caller opened, so the statement was filed under
`unit_107`; the build now takes the file a unit is open on at every call site
(all must agree), and the layout makes such a reader's records `child`.

Method, the comparison pair by pair, and the caveats -- one-line `if`
assignments are invisible to the parser (checked: none writes a path a
copy-based link relies on), links by index or position are not covered, a
pointer aimed at several tables is not resolved: `links_experiment.md`,
`scripts/measure_links.py`.

## Input-file layouts (2026-09-29)

`tamandua/index/layouts.py` and `swatplus-layouts` derive what SWAT+ reads
from each input file, column by column, in read order: the read statement's
variables (`IOUse.fields`) expanded through the derived types they land in.
It runs on any facts file, the bundled one included, so it needs neither the
parser nor a checkout. The first consumer is the dataselector, whose schema is
otherwise a static extraction from one swatplus-editor commit.

- **257 of 257** layouts on 62.0.0 have a complete main record; 260 of 260 on
  `97ca231` (252 and 255 before the two layout fixes above).
- On Ames, **46** of 109 files have a layout, against 37 in the dataselector's
  static schema (44 before the per-row name fix above added `pcp.cli` and
  `tmp.cli`). Of those, 27 are read value-for-value and 9 read a leading run
  with the tail (usually `description`) unread; the 2 that read more than the
  row holds are `file.cio` and `soil_plant.ini`, whose Ames form is the
  layout's `alternative`.
- Between 62.0.0 and `97ca231`, 10 files' records changed and 8 files
  appeared -- what a frozen schema misses.

Two build fixes came with it, both changing what the bundled snapshot says:
the twelve `.con` files were filed under `hyd_read_connect`'s dummy argument
`con_file`, and are now resolved through its call sites; and the two
`backspace 107` statements written without parentheses were dropped, and are
now kept on the right file. Method, numbers and caveats (header names differ
from Fortran names; branch conditions are not in the facts):
`layouts_experiment.md`. Links between files are the section above.

The dataselector pin moved to its published v0.2.0 (`0c73c64`) the same day:
it compiles, and its standalone MCP server lists the same six tools and
answers against Ames through `tamandua.mcp.client`. Its "Set Up This
Workspace" installs Tamandua but not the parser, which building layouts from a
live checkout needs.

## The parser pin moved again (2026-09-29)

`7a6e21ec` → `110c2a2`, for the corpus's `01adce1`. A comment aligned under a
declaration's inline comment, with no leading `|`, was attributed to the *next*
declaration: `basin_control_codes%nam1` carried `pet`'s method codes
("0 = Priestley-Taylor ... not used") under `nam1`'s own correct file and line.

Rebuilt on 62.0.0 with both parsers and diffed:

- **102** derived-type fields changed description. Nothing else moved:
  procedures, I/O, loops, writers and module variables are identical, and the
  source fingerprint is unchanged.
- **221 pass, 0 skipped** with source, parser and Ames present (excluding
  `tests/test_ant_harness.py`), before and after.
- The schema scanner is still stdlib-only: both builds ran with `fparser`
  not installed.

The bundled snapshot and its RHS sidecar are rebuilt from the new pin; only
`provenance.parser_commit`, `generated_at` and those field descriptions differ.

## The parser pin moved (2026-09-15)

`docs/pins.toml` pinned corpus commit `2daa14ae`, which **no longer exists**:
the corpus rewrote its history for its public release, so `actions/checkout`
could not resolve that ref and `release.yml` could not have built. The pin is
now `7a6e21ec` (main), and the two guards in `tests/test_config.py` moved with
it.

Verified against a real SWAT+ 62.0.0 checkout (`de210d6`, 648 files), not just
the synthetic fixtures:

- Full-tree build succeeds, 734 procedures and 510 derived types -- the same
  figures as the previous parser.
- **187 pass, 0 skipped** with source and the Ames dataset present.
- Tamandua's two entry points, `BuildConfig` and `FortranScanner`, are
  unchanged, and every field it reads is still there.
- `FortranScanner.scan()` still leaves `called_by`, `call_paths` and
  `CallRef.resolved` empty, so `tamandua/index/analyze.py` is still required.
  The corpus grew its own semantic layer (`parser/semantic.py`), but `scan()`
  does not run it.
- The **schema scanner is still stdlib-only** -- only `parser/ast_index.py`
  imports `fparser`. Verified by scanning with `fparser` blocked from
  `sys.meta_path`. `release.yml` checks the corpus out rather than installing
  it, so this is load-bearing.

## Module-level variables are now indexed (format 3)

The index kept two of the three classes of Fortran name -- derived-type
components and procedure arguments/locals -- and dropped the third. Module-level
variables were parsed and discarded: `input_filenames` read a name and a type
off `project.modules` to resolve input filenames and threw the rest away. So
the index could describe the type `aquifer_dynamic` in full while unable to say
that `aqu_d` existed, what type it had, or which module owned it -- although
SWAT+ keeps nearly everything in module-level instances of derived types, as
`field_path` has always noted.

Measured against the pinned tree (SWAT+ 62.0.0, parser `7a6e21ec`):

| | |
|---|---|
| Module-variable declarations | **2,018** across 66 modules |
| Distinct bare names | 2,003 |
| Names declared in more than one module | **15** |
| Records carrying name, type, declaration and line | 2,018 -- all |
| ... also carrying a description | 539 |
| ... also carrying units | 154 |
| ... also carrying an initial value | 474 |
| Carrying the `parameter` attribute | 10 |
| Snapshot cost | **+571,536 bytes on the base file, +8.94%** |
| Source `(module, variable)` pairs matching object symbols | 2,014 of 2,018 |
| Object-only `_mp_` symbols | 119, all module procedures |

Everything above is reproduced from the pinned tree (`de210d6`, parser
`7a6e21ec`) except the last two rows, which need a real ifx build and are
carried from the review that requested this change.

**Three review figures did not survive reproduction.** They were taken on the
same pins, so the discrepancy is in the measurement, not the tree:

- Documentation was reported as 638. It is **539** descriptions and **154**
  units -- 638 is neither, nor their union.
- The `parameter` count was reported as 4, which was the number of source
  declarations with no matching object symbol. **10** carry the attribute. The
  two are different questions, and 10 is the right filter for a symbol map: a
  `parameter` has no runtime storage whether or not the compiler emitted a
  symbol for it.
- The snapshot cost was reported as +382,883 bytes (+5.72%) against a
  6,698,241-byte base. The base is **6,393,448** bytes -- byte-identical to
  what was already bundled, which is how we know the rebuild is reproducible
  -- and the section costs **+571,536** bytes, **+8.94%**. Half again as much
  as reported.

The sidecar decision is unchanged and now rests on the corrected figure: an
equivalent sidecar carries the same ~572 KB of records, so it still saves
nothing while adding matching, versioning and stale-artifact failure modes.

**The keying is the point.** `hsaltb_d` is declared in both
`output_ls_salt_module` and `salt_module`. A lookup on the bare name has to
pick one, and `tools/generate_fortran_symbols.py` in vsc_ifx_debug picks by
sorting the mangled symbols -- so the winner is whichever *module name* sorts
first, unrelated to the scope the question came from, while routines such as
`gwflow_canal_div` explicitly import `salt_module`'s version. So
`module_variables` is keyed `(module, name)` and `module_variables_named`
returns the whole candidate set rather than choosing. `colliding_module_variable_names`
reports which names cannot be resolved on the bare name at all.

`is_parameter` is stored rather than re-derived by consumers: a `parameter` has
no runtime storage and therefore no object symbol, so anything projecting a
debugger symbol map must exclude those 4 -- and should not need its own Fortran
attribute parser to find out which.

**The bundled snapshot was rebuilt** against the pinned source and parser, so
both format counters are at `3` and `tamandua/data/` carries the section. From
a plain install, `aqu_d` now answers `aquifer_module:56` and
`colliding_module_variable_names` returns its 15 entries.

Two tests guard it, and the second exists because the first is not enough on
its own: formats 1 and 2 stay readable and the new section loads *empty* from
them, so a stale bundle would answer every module-variable query with "not
found" while loading without complaint. That is exactly how the format-1
bundle went unnoticed while answering every `breakpoint` query with zero loops,
so `test_the_bundled_snapshot_carries_module_variables` asserts the records are
really there rather than trusting the version number.

## The server now picks its own source (2026-09-16)

A server aimed at the wrong checkout answers confidently, correctly, and about
code the caller is not looking at. That happened: a Codex config pinned
`--source` at `swatplus-main`, the checkout had long since been superseded by a
working branch, and every answer it gave was internally correct and about the
wrong tree. It took a full investigation to notice, and only because that
client thought to call `provenance` unprompted.

Two causes, both now addressed.

**Nothing said which tree was being served.** `initialize` returns an
`instructions` string every client reads before its first tool call. It now
carries the source:

    Source: /repo/src at commit de210d64db4f, re-read whenever that tree
    changes. Confirm it is the checkout you are reasoning about before quoting
    any file and line.

Once per session, not per call, so the warning costs nothing at the scale that
matters. The bundled case says plainly that it is a fixed release and that the
path in its provenance names the machine that built it -- the mistake that path
otherwise invites.

**A path had to be written down at all.** Without `--source`, `--facts` or
`$SWATPLUS_SOURCE`, the server went straight to the bundled snapshot; the
working directory was never consulted, even though `resolve_source` already
knew how to recognise a checkout. So every editor config needed a hand-written
absolute path, and a hand-written path is exactly what goes stale.

`auto_source()` now decides from the working directory. An editor starts an MCP
server inside the project it has open; a desktop chat app has no project and
starts somewhere neutral. That one fact separates the two cases, so the same
config serves both:

| Where it starts | What it serves |
|---|---|
| a SWAT+ checkout | that tree, live |
| anywhere else | the bundled snapshot |
| a checkout it cannot index | the bundled snapshot, **and says why** |

That last row matters: falling back is right -- a caller who merely happens to
be in a checkout without the parser is better served by the release than by a
dead server -- but falling back *silently* is the defect this whole section is
about, so the reason is appended to the source note.

`--source` and `--facts` still pin deliberately and win over the automatic
choice. Verified across all four cases.

## Two defects the pin bump exposed

Neither was caused by the new parser; both were invisible until it gave a
second opinion to compare against. That is the ninth and tenth entry for
"found by ordinary use, not by a harness".

**Loop scope missed 172 real loops.** `index/scope.py` matched `do` only at the
start of a line, but SWAT+ packs whole loops onto one line behind a `;` --
`buf = 0.0; do k = 1, n; buf(k) = soil1(j)%str(k)%c; end do`, 133 times in
soil_nutcarb_write.f90 and 39 in soil_carbvar_write.f90. Every line inside one
reported **no scope at all**, so `breakpoint` offered no index variable to pin
-- the exact silent-wrong-answer that module exists to prevent. Fixed with a
quote-aware statement splitter and guarded by three tests in `test_scope.py`
(confirmed to fail against the previous code). Measured after the fix: 2,833
loops in common with the parser, **zero disagreement on any end line, none
invented**. The 19 the parser still finds are all in gwflow_pond.f90, the one
file whose `do`/`end do` do not balance, still reported unresolved rather than
guessed at.

**The bundled snapshot was two formats stale, and half of it was missing.**
`tamandua/data/swatplus-facts.json` shipped as `snapshot_format: 1` with
`parser_commit: 2daa14ae`. Format 1 is still *readable*, so it loaded silently
while missing everything format 2 added: per-procedure `arguments`, `locals`,
`uses` and `select_cases`, and `index`/`end_line` on every loop. Served from
that file, `aqu_read` reported 0 uses and 0 locals, and **every** `breakpoint`
query returned 0 loops. Rebuilt against `de210d6` with the new parser;
`aqu_read` now reports 4 uses and 9 locals, and a write inside a packed loop
yields `k == <value>`.

The sidecar was the other half. `swatplus-build` writes two files -- the
compact facts, and `swatplus-rhs.json` carrying the assignment expressions --
and `load_snapshot` treats the sidecar as optional-by-presence. Only the facts
file had ever been bundled, so on a plain `pip install` **every one of the
11,495 writer expressions read `unavailable`**, while the downloadable release
asset answered them fine. `release.yml` asserts expressions are available for
the dist asset and never checked the bundled copy, which is why it went
unnoticed. Both halves now ship: `writers` for `db_mx%aqudb` returns
`db_mx%aqudb = msh_aqp` from a bare install, and 10,119 of 21,598 writer
records carry an expression.

Package data goes 4.34 MB -> 7.77 MB: 6.39 MB of format-2 facts plus the
1.38 MB sidecar. Four tests in `test_snapshot.py` now assert the pair ships
together, matches on fingerprint and parser commit, answers with a real
expression, and is the current format; `release.yml` runs them against the
bundled copy before publishing. Three of the four fail if the sidecar is
removed.

## Derived-type field declarations are now indexed (format 4)

Module variables kept their full declaration string -- `type (soil_profile),
dimension(:), allocatable :: soil` -- so a consumer could tell an allocatable
array from a scalar. Derived-type *components* kept only the bare type name:
`soil_profile%phys` reported `type (soil_physical_properties)` with no way to
know it was `dimension(:), allocatable`. The parser always carried it --
components are `VariableRef` objects with a `declaration` attribute, same as
module variables -- Tamandua's conversion in `build.py` just never read it off
the component and never stored it on `Field`.

Measured against the pinned tree (SWAT+ 62.0.0, parser `7a6e21ec`), holding
source commit and parser commit fixed so the only difference from the
previous bundled snapshot is this field:

| | |
|---|---|
| Derived-type fields | **6,877**, across 510 types |
| ... now carrying a declaration | **6,877 of 6,877** -- all |
| ... whose declaration says `allocatable` | **355** |
| ... whose declaration says `dimension` (fixed-size arrays included) | 358 |
| Snapshot cost | **+426,549 bytes on the base file, +6.12%** (6,964,984 -> 7,391,533 bytes) |

That last row is the whole reason to measure rather than guess: 355 fields
were reporting as indistinguishable from a scalar to any consumer, for a
6.12% file-size cost to fix it.

**The same two traps as the module-variable section, handled the same way.**
`Field` gained `declaration: str | None = None` -- a default, not a required
argument, so `Field(**f)` still loads every existing snapshot's six-key field
dicts without raising. `INDEX_FORMAT_VERSION` and `SNAPSHOT_FORMAT` both moved
to `4`; `READABLE_SNAPSHOT_FORMATS` now lists `1`, `2`, `3` explicitly ahead of
the current format, so a pre-format-4 file keeps loading -- with `declaration:
None` on every field, exactly as formats 1 and 2 still load with
`module_variables` empty. The guard against that going unnoticed a second time
is `test_the_bundled_snapshot_carries_field_declarations`, which asserts the
shipped file's fields actually carry declarations (and that at least one says
`allocatable`) rather than trusting the version number; a companion test,
`test_a_format_three_snapshot_loads_fields_with_no_declaration`, pins the
old-format read path itself. Both are new in `tests/test_snapshot.py`, next to
`test_the_bundled_snapshot_carries_module_variables`, which they were modelled
on.

`describe_type` (`tamandua/mcp/server.py`) now returns `declaration` alongside
`type`, `units` and `means` -- it was the obvious consumer, since it answers
"what does `aqu_d(iaq)` actually contain" field by field.

`module_variable` had the same gap one layer up: its response already derived
`type`, `units` and `parameter` from `ModuleVariable.declaration`, but never
handed back the declaration string itself, so it could not say "allocatable"
any more directly than `describe_type` could before this change. Fixed the
same day, no format bump needed -- `declaration` was already stored on
`ModuleVariable` since format 3, so this was only the tool's response
shape, guarded by `test_module_variable_surfaces_the_declaration`.

**The bundled snapshot was rebuilt** against the pinned source and parser, so
both format counters read `4` and `tamandua/data/swatplus-facts.json` carries
a `declaration` on all 6,877 fields.

## Not taken up

`IOOperation.condition` gives the `if` guard wrapping an I/O statement
(verified: a guarded `write` reports `if (pco%day_print == "y") then`). Nothing
here surfaces it yet. It is not what `scope.condition_for` builds -- that one
pins loop index variables for a debugger breakpoint -- so it would be an
addition, not a replacement.

**Unrelated, and resolved.** `tests/test_ant_harness.py` uses
`httpx.MockTransport`, which httpx 1.0 removes -- those 5 tests fail on an
httpx 1.0 prerelease. `pyproject.toml` has capped the dev extra at
`httpx>=0.27,<1` since `ae0b9f7`, with a comment saying why; it resolves to
0.28.1 and the 5 pass (2026-09-29). Nothing to do with the parser.

**Verified on real source 2026-08-27.** The pinned parser handles the complete
648-file SWAT+ 62.0.0 tree, and the frozen navigation evaluation is 12/12.
Still unverified against the new scanner: the eight-question byte comparison
(grep 194,675 B · index 11,639 B) and the field-doc coverage figure (4,003 of
6,904), both measured with swatplus-doc-builder.


## What exists

- `tamandua/index/` — parse, render, install pointers, snapshot, scope
- `tamandua/mcp/server.py` — 21 read-only tools over the same objects
- `tamandua/mcp/client.py` — generic MCP stdio client
- `tamandua/output/reader.py` — query a run's output, refuses files it cannot index safely
- `tamandua/index/layouts.py` — input-file column layouts in read order, from the facts
- `tamandua/index/reads.py` — where each value is read, and how; `programs.py`
  — the main program in `main.f90.in`, indexed as a procedure
- `tamandua/index/operators.py` — which function an operator on whole records
  calls; `operator_effects.py` — what it does to each field;
  `operator_report.py` — `swatplus-operators`, the offline report
- `tamandua/index/output_columns.py` — which `WRITE` item fills a printed
  column; `output_formats.py` — each write's format and where it puts values;
  `output_columns_cli.py` — `swatplus-columns`
- `tamandua/index/compare.py` — two versions' facts compared; `compare_cli.py`
  — `swatplus-compare`; `dataset_check.py` — the paired DataSelector check
- `tamandua/index/pinned.py` — source lines from a tree proven to match the
  facts; `names.py` — what a name stands for in a routine; `claims.py`, `switches.py`, `follow.py` — the verification pilots;
  `verify_cli.py` — `swatplus-verify`
- `swatplus-build` — writes `swatplus-facts.json` plus the optional-by-presence
  `swatplus-rhs.json` sidecar of assignment statements, reads and the
  statements read from (both are release assets; use `--no-rhs` for base facts
  only, which leaves `uses` unanswerable); `--markdown` adds the greppable
  rendering and the instruction pointers for tools that cannot run a server
- `swatplus-layouts` — writes those layouts as JSON from a facts file (default:
  the bundled one), each column with the rows of other files it references;
  `--links` lists every link and every comparison that shows none



## Resolved

**Distribution.** The parser is separate (`swatplus-reference-corpus`, and
`swatplus-doc-builder` before it), so this used to be unusable by anyone
outside the team. The facts file and validated expression sidecar split
building from serving: the parser is now a build-time dependency only, and the
release workflow publishes JSON the server answers from with neither the
parser nor a SWAT+ checkout present.

## Where the findings are

| Document | Question it answers |
|---|---|
| [`index_experiment.md`](https://github.com/tugraskan/SWATPLUS-TACI/blob/8760e3d/docs/index_experiment.md) (archived) | Index vs grep, measured, with the script |
| [`output_reader_experiment.md`](https://github.com/tugraskan/SWATPLUS-TACI/blob/8760e3d/docs/output_reader_experiment.md) (archived) | Reading a run's output, and the files that cannot be indexed safely |
| `layouts_experiment.md` | Deriving input-file layouts from the facts, measured on Ames and across two SWAT+ trees |
| `reads_experiment.md` | Indexing the main program, and where each value is read, with a recall audit on 62.0.0 and 62.0.1 |
| `record_operators_experiment.md` | Which function whole-record arithmetic calls, checked against gfortran, and what those functions leave out |
| `output_columns_experiment.md` | Which `WRITE` item fills a printed column, checked against gfortran and real files |
| `version_comparison_experiment.md` | What changed between two versions, what only moved, and which dataset rows it touches |
| `verification_pilots_experiment.md` | Whether one call, switch, parameter or pool is what someone says, at a pinned line |
| `investigate_experiment.md` | The opt-in `investigate_source` tool: routing, limits and payload sizes |
| `links_experiment.md` | Which column names a row of another file, from the comparisons SWAT+ makes, against the editor schema's foreign keys |
| `ant_integration.md` | Testing local models, and whether to fold this into ANT |
| [`launch_checklist.md`](https://github.com/tugraskan/SWATPLUS-TACI/blob/8760e3d/docs/launch_checklist.md) (archived) | Everything between "code is ready" and "someone else can install it" |

The three marked archived never came across in the fork; the links pin the
archived repository's last commit, `8760e3d`.

Three earlier experiment write-ups (`three_arms.md`, `mcp_vs_index.md`,
`adoption_eval.md`) were removed in the 2026-08-26 declutter: their headline
conclusion — that a checked-in file beats an MCP server, so don't build the
server out — was overturned by the real-session evidence summarised above.
Their surviving findings are in this document. The originals are in the
archived repository's history ([github.com/tugraskan/SWATPLUS-TACI](https://github.com/tugraskan/SWATPLUS-TACI)).


## Worth carrying forward

Eight defects in this work were found by ordinary use and none by any harness: an
ambiguous column that cost eight tool calls, a variable index keyed on the wrong
thing, a dead `python -m` entry point, a correct tool result that read as a
failure, a dropped column in heterogeneous rows, and 159 files miscounted from a
missing loop form, input files keyed by expressions instead of their source
defaults, and a long-running server that kept serving its startup snapshot.

Every one was invisible to measurement and obvious within one real question.
The links work added two more of the same kind: a per-row name line read as a
title, which hid six weather files' layouts entirely, and a routine reading a
unit its caller opened, which filed `management.sch`'s operations under
`unit_107`. Both surfaced by following a link to a column that should have
been there.
The two post-fork fixes were adapted from archived commits `c5fa088` (live
freshness) and `8760e3d` (input filenames); Tamandua also retains its stronger
parser-level input resolution at the pinned parser commit.
