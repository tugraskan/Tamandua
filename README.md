# Tamandua

Makes the coding assistant you already use — Claude Code, Copilot, Codex, a
local model — cheaper and more accurate on SWAT+.

It is not an assistant. It builds a **facts-only index** of the SWAT+ Fortran
source, from static analysis alone, and serves it as **MCP tools** and as a
file in your checkout. Procedures with locations -- the main program in
`main.f90.in` among them -- the call graph with every call site, file I/O with
unit numbers, variable writes by field path and where each value is read, loop
headers with their index variables, derived types with the units and meaning
the source documents inline. Nothing in it is written by a model.

- **Dependency pins:** [`docs/pins.toml`](docs/pins.toml)

## Use it

**If you just want the tools** — no SWAT+ checkout or parser:

```bash
pip install "git+https://github.com/tugraskan/Tamandua.git@v0.1.1"
```

The tagged package includes the pinned SWAT+ facts snapshot, verified fresh by
the release workflow -- pin a tag for that guarantee. Drop the `@tag` to track
`main` instead, which is the better choice once you have your own SWAT+
checkout (the server reparses that live, so the bundled snapshot is unused
anyway):

```bash
pip install --upgrade "git+https://github.com/tugraskan/Tamandua.git"
```

The future PyPI distribution name is `swatplus-tamandua` (`tamandua` is already
owned by an unrelated project). Point your assistant at the server with no
machine-specific paths:

```jsonc
// .mcp.json (Claude Code) — VS Code uses .vscode/mcp.json, where these
// entries nest inside a top-level "servers" object instead.
{
  "mcpServers": {
    "swatplus-source": {
      "command": "swatplus-mcp",
      "args": ["--compact"]
    }
  }
}
```

**If you have a SWAT+ checkout and the parser**, point the server directly at
the source:

```bash
swatplus-mcp --source /path/to/swatplus --compact
```

The running process fingerprints the working Fortran tree before each request.
It reparses only after an edit, so the next answer follows the source without a
manual rebuild or server restart.

To produce a portable facts file for someone else:

```bash
cd <your swatplus checkout> && swatplus-build
```

That writes `swatplus-facts.json` and nothing else. A server started with
`--facts` notices when that file is replaced and reloads the newest complete
snapshot without restarting. The package-bundled release snapshot remains
static by design.

**Shorter source lookups.** `find_procedure` and `file_io` return full details
by default. Pass `summary: true` to `find_procedure` for the location, kind,
module and counts of imports, arguments, locals and SELECT CASE blocks. Pass
it to `file_io` for total and omitted I/O sites by operation, with up to three
procedures per operation and three source lines per procedure. Omit `summary`
or set it to `false` for the complete response. Both modes retain scanner
advisories and work with either JSON or compact output.

**Batch source lookups.** `batch` takes `calls`, an array of one to eight
items with the source tool's `name` and its usual `arguments`. For example,
send several `callers` requests in one call. Results keep the input order and
each item carries its own result and scanner advisories or its own error.
Batch returns structured JSON in both output modes. It accepts indexed source
tools such as `callers`, `find_procedure` and `file_io`. Each item is limited
to 8,000 bytes in the batch JSON, including its advisories. An oversized item
returns an error with a way to retry, and the remaining items still run.
`output_column`, `read_output`, `trace_variable` and nested `batch` calls are unavailable in a
batch.

**One short reply per question (opt-in).** Start the server with `--investigate`
to add `investigate_source`. Pass a question that names a variable, procedure or
file, or one exact `target`:

```json
{"question": "Where is aqu_d%rchrg set?"}
{"target": "aqu_d%rchrg", "task": "variable", "section": "uses", "offset": 6}
```

It returns `file:line` sites grouped with their surrounding conditions, total and
shown counts, and the calls that return what it left out. A reply is at most 8,000
bytes. Ambiguous names return candidates instead of a choice. It is larger than a
single `callers` or `writers` call, so use those for a simple or complete list.
Remove the flag to switch it off. The other tools do not change either way. No
model has been tested with it yet. Interface, sizes and limits:
[`docs/investigate_experiment.md`](docs/investigate_experiment.md).

**Input-file layouts.** What SWAT+ reads from each input file, column by
column, in read order -- derived from the facts, with every column citing its
declaration and every record the statement that reads it:

```bash
swatplus-layouts --file hru-data.hru                 # one file, bundled facts
swatplus-layouts --facts swatplus-facts.json --out swatplus-layouts.json
swatplus-layouts --links                             # every link between files
```

It needs neither the parser nor a checkout. To follow your own tree, build its
facts with `swatplus-build` first and pass them with `--facts`. It reports
what the model reads, not everything a file may hold, and carries no header
names; see [`docs/layouts_experiment.md`](docs/layouts_experiment.md).

**Buffered input rows.** Facts format 11 and layout format 3 preserve the
physical read and its internal parse. On SWAT+ dev `b47b6ff`, `plants.plt`
has a 58-field main record. The optional `buffered.retry` describes a second
parse of the same row after a failure. It requires 55 fields and nonzero
`bsn_cc%nam1`. Check that setting in the selected dataset before applying
the three defaults after field 53. Rebuild older facts to get this evidence.
The bundled 62.0.0 layout still describes direct reads of 56 or 57 fields.

**Links between input files.** A column whose value names a row of another
file carries `references`: `hru-data.hru`'s `land_use_mgt` → `landuse.lum`
`name`, evidence `hru_read.f90:71`. SWAT+ declares no foreign keys; it
searches at run time, and each link is one of those searches in the source --
directly, through a routine like `search`, or through a copy -- never a guess
from names that look alike. Against the editor schema's foreign keys, and what
neither covers: [`docs/links_experiment.md`](docs/links_experiment.md).

**Where a value is used.** `writers` says what assigns a variable; `uses`
says where its value is read, and how -- in a formula, a condition, a call, an
output list -- with the statement:

```
path|at|in|kind|detail|statement
hru%lumv%bmp_sed|smp_bmpfixed.f90:46|smp_bmpfixed|assignment|sedyld|sedyld(j) = sedyld(j) * (1. - hru(j)%lumv%bmp_sed)
bmpuser_db%bmp_sed|structure_set_parms.f90:103|structure_set_parms|copy|hru%lumv%bmp_sed|hru(j)%lumv%bmp_sed = bmpuser_db(istr)%bmp_sed
```

(`uses bmp_sed` against SWAT+ 62.0.1, from `swatplus-mcp --compact`.)

A bare name matches the field under any parent; a full path
(`hru%lumv%bmp_sed`) only that path and what it holds. A `copy` only moves
the value, so a field whose every read is a copy is never computed with under
that name -- `bmp_bac` -- and no rows at all means it is never read. The
reads and statements are in `swatplus-rhs.json`, beside the facts. Kinds,
limits and the recall audit: [`docs/reads_experiment.md`](docs/reads_experiment.md).

Facts older than index format 12 leave out assignments with brackets inside a
subscript of the target, such as `a(max(i,1)) = 7`; rebuild them with `swatplus-build`.
Facts built with index format 7 or later include free-form logical IF assignments in
`writers`, for example `if (pco%int_day <= 0) pco%int_day = 1`. The RHS sidecar
keeps the complete logical statement and the site uses the starting source line.
The bundled SWAT+ 62.0.0 facts include these assignments and their context.
Older format 6 facts still load and report the coverage gap. Run
`swatplus-build` in the source checkout to rebuild both files.
The writer index records source statements. It does not trace writes through
procedure arguments or establish whether a condition is true at runtime.

**Surrounding conditions and loops.** `context_at` takes a procedure and source
line. With index format 8 it shows the enclosing IF and CASE branches and DO
loops, outermost first, with the original headers and line numbers. An ELSE IF
or ELSE also identifies the earlier tests that must be false to select it.
Results describe the lexical source. Queries on a block header or terminator
show its outer context, and a logical IF includes its own source span. The tool
flags ambiguous packed statements, unsupported constructs and missing context
in older facts. It works from the base facts without the RHS sidecar.

**Trace a variable.** `trace_variable` takes an exact path such as
`hnb_d%denit` or `pco%int_day_cur`. It brings together declaration and
initializer text, READ sites, assignments, uses and output sites, with source
locations and enclosing conditions when indexed. Possible whole-record writes
and outputs have separate sections. Possible copy inputs report an earlier READ
and one indexed copy in the same procedure. The trace does not establish
runtime order. For the output column a field is printed in, use `output_column`.
Results include counts and omissions by section. Use `section` with its
`next_offset` as `offset` for the next page, or change `limit` up to 20 rows
per section. Full statement text and value uses depend on the RHS sidecar.

**Arithmetic on whole records.** `hrc_a(j) = hrc_a(j) / time%yrs_prt` divides a
whole record, and runs a function (`carbon_residue_gl_div`) that no `call`
names. Facts built with index format 9 say which function each such operator
runs. `callers` and `callees` list these apart from ordinary calls, `writers`
and `trace_variable` show them on the statements they affect, and
`record_operators` shows what the function does to each field. An operator that
cannot be settled from the source is reported as unresolved, with the reason.
Older facts still load and say that operators are not indexed.

The same evidence as an offline report, for one module, function, record or
calling procedure:

```bash
swatplus-operators --module carbon_module --out build/record-operators/carbon.md
```

It lists fields a function never assigns, assigns twice or combines with the
wrong arithmetic, and separates those the caller handles itself from those to
review. It is a reading list from static source, not a list of model errors.
Method and limits: [`docs/record_operators_experiment.md`](docs/record_operators_experiment.md).

**Where a printed column comes from.** `output_column` traces a label in an
output file to the `WRITE` item under it:

```bash
swatplus-columns hru_nb_day.txt --column denit      # hnb_d%denit, hru_output.f90:75
swatplus-columns hru_nb_day.txt --column denit --check run/hru_nb_day.txt
```

The answer cites the header, units row, `WRITE`, `FORMAT` and declaration, and
keeps the unit the file prints apart from the unit the source comment gives. A
label printed twice is ambiguous until you pass `position`. A label over another
item is a `label_conflict`, and a place the source does not settle stays
`unresolved` with the reason. `--check` compares the top of an actual file and
reports it as measured. It gives a first value only when the header, units row
and whole data row are ones the source could have printed. Needs format 10 or newer facts. Method, worked examples and
limits: [`docs/output_columns_experiment.md`](docs/output_columns_experiment.md).

**What changed between two versions.** Build facts for each checkout with the
same parser, then:

```bash
swatplus-compare --old old/swatplus-facts.json --new new/swatplus-facts.json --out report.md
```

It compares what each input file's reads consume (column order, type, repeats,
defaults, links), then assignments, the conditions around them, and operator
effects. A statement found on another line is counted, not listed as a change,
and the count says whether the conditions around it are the same. `--json`
gives the whole result. Add `--dataset <TxtInOut copy> --dataselector
<mcp-server.js>` to have DataSelector check one dataset against both versions
and count the rows each change touches, including rows that still parse but
fill other variables. Nothing is run, so effects are labelled `predicted,
unverified`. Method and limits:
[`docs/version_comparison_experiment.md`](docs/version_comparison_experiment.md).

**Checking one claim against the source.** `swatplus-verify` is a set of four
pilots. It quotes lines only from a checkout whose fingerprint matches the facts:

```bash
swatplus-verify call hru_control et_pot hru_control.f90:297 --source swatplus --out call.json
swatplus-verify recheck call.json --facts new/swatplus-facts.json --source new/swatplus
swatplus-verify switch bsn_cc%pet --source swatplus
swatplus-verify follow nut_nminrl --variable soil1%mn%no3 --budget hnb_d --source swatplus
```

`call` says whether A calls B at a line and returns a citation; `recheck` finds
that citation in another revision. `switch` keeps a switch's default, documented
options and tested values apart. It follows renamed imports. If two modules
declare the same path, choose the defining module with `--module basin_module`.
`follow` takes one parameter or pool across one call and sets pool updates
beside budget updates. What it cannot settle is
`uncertain` or listed under `gaps`. Nothing is run. Method and limits:
[`docs/verification_pilots_experiment.md`](docs/verification_pilots_experiment.md).

## Pairs with dataselector

[`swatplus-dataselector`](https://github.com/tugraskan/swatplus-dataselector)
serves the other half: what a column in an *input* file means, and what is in
a real `TxtInOut` dataset. The two don't overlap — this one knows what the
Fortran does, that one knows what the files hold. Run both and tell your
assistant which is for which.

## Layout

```
tamandua/
├── index/             # build the facts, render, install pointers, snapshot
│   ├── build.py       #   static analysis -> SourceIndex
│   ├── snapshot.py    #   read/write swatplus-facts.json, so serving needs no parser
│   ├── render.py      #   SWATPLUS_INDEX.md
│   ├── install.py     #   assistant instruction-file pointers
│   ├── scope.py       #   loop nesting, for conditional breakpoints
│   ├── context.py     #   IF, CASE and DO context around a source line
│   ├── trace.py       #   evidence for one variable path, by section
│   ├── investigate.py #   one question routed to a few lookups, opt-in
│   ├── programs.py    #   the main program in main.f90.in, as a procedure
│   ├── reads.py       #   where each value is read, and how
│   ├── operators.py   #   which function an operator on whole records calls
│   ├── operator_effects.py # what that function does to each field
│   ├── operator_report.py  # swatplus-operators, the offline report
│   ├── output_formats.py # the FORMAT of each write, and where it puts values
│   ├── output_columns.py # which WRITE item fills a printed column
│   ├── output_columns_cli.py # swatplus-columns
│   ├── compare.py     #   what changed between two versions' facts
│   ├── compare_cli.py #   swatplus-compare, the report
│   ├── pinned.py      #   source lines, only from a tree that matches the facts
│   ├── names.py       #   what a name stands for in a routine: imports, hosts, renames
│   ├── claims.py      #   "A calls B here", checked and rechecked
│   ├── switches.py    #   one switch: default, documented, tested
│   ├── follow.py      #   one parameter or pool across one call
│   ├── verify_cli.py  #   swatplus-verify
│   ├── dataset_check.py # one dataset against both versions, by DataSelector
│   └── layouts.py     #   input-file column layouts and the links between files
├── mcp/server.py      # 21 read-only tools over the same objects
├── mcp/client.py      # generic MCP stdio client (talk to another server)
├── output/reader.py   # query a run's output files
└── config.py          # loads docs/pins.toml
```

## Develop

```bash
export SWATPLUS_SOURCE=/path/to/swatplus
export SWATPLUS_REFERENCE_CORPUS=/path/to/swatplus-reference-corpus  # the parser
python -m pip install -e ".[dev]"
pytest
```

The parser is a build-time dependency only: the bundled facts file lets the
installed server run with neither it nor the SWAT+ source. Pass `--facts` to use another snapshot or `--source`
to build live from a checkout.

```bash
# builds swatplus-facts.json plus sibling swatplus-rhs.json by default
swatplus-build --facts dist/swatplus-facts.json --out dist/SWATPLUS_INDEX.md

# serve them with nothing else installed
swatplus-mcp --facts dist/swatplus-facts.json
```

Tagging `v*.*.*` runs [`.github/workflows/release.yml`](.github/workflows/release.yml),
which builds all three artifacts against the pinned commits, deletes the
checkouts, verifies the snapshot and sidecar still answer, and publishes them.

## Principles

Facts only — if a model wrote it, it does not go in the index. Every claim
carries its file and line. Measure before concluding; findings live in
`docs/*_experiment.md` with the script that produced them. Eight defects in this
work were found by ordinary use and none by any harness, so prefer running the
thing over reasoning about it.

[release]: https://github.com/tugraskan/Tamandua/releases
