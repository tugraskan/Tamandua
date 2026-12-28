# What changed between two versions

**Question.** Given facts for two SWAT+ versions, can the differences that
matter to a dataset or a result be told apart from code that only moved, and
can the files and rows they touch be named?

**Answer.** Yes, for what the facts hold. Between release 62.0.0 and dev
`5ed5c9b`, 23 input files changed and 33 only moved. 8,142 assignments have the
same text on another line, but that is not the same as unchanged: 7,238 are
under the same conditions and loops, 586 are not, and for 318 it cannot be
determined. Nothing was run: every effect named is a place to look.

Code: `tamandua/index/compare.py` (the comparison), `dataset_check.py` (the
paired DataSelector check), `compare_cli.py` (`swatplus-compare`). Recount:
`scripts/check_comparison.py`.

## Use

```bash
swatplus-build --source <old checkout> --facts old/swatplus-facts.json
swatplus-build --source <new checkout> --facts new/swatplus-facts.json
swatplus-compare --old old/swatplus-facts.json --new new/swatplus-facts.json --out report.md
swatplus-compare ... --json --out report.json          # everything, never cut
swatplus-compare ... --section inputs --file plants.plt
swatplus-compare ... --section guards --variable time%step   # edited conditions, with or without the assignment
swatplus-compare ... --expect-old de210d6 --expect-new 5ed5c9b
swatplus-compare ... --dataset <TxtInOut copy> --dataselector <dataselector>/dist/mcp-server.js
```

Keep each facts file in its own folder, because its sidecar has a fixed name.
Without `--old`, the bundled release is used. The exit status is 0 when the
comparison was made, 1 when a section or the dataset check could not be, or a
filter matched nothing, and 2 when an input could not be read.

From Python:

```python
from pathlib import Path
from tamandua.index import compare_facts
report = compare_facts(Path("old/swatplus-facts.json"), Path("new/swatplus-facts.json"), sections=["inputs"])
```

`compare_indexes` takes two loaded indexes. `dataset_check.compare_dataset`
adds the dataset check. It takes the report and the two indexes it was made
from, and refuses before asking DataSelector unless fingerprint, commit, parser
and index format agree on each side. A part unknown on either side is refused
too, so facts built outside a git checkout, which record no commit, cannot be
used for the dataset check. There is no MCP tool for this: the dataset check
starts a program, and no MCP caller should be able to name one.

## How things are matched

Line numbers are evidence, never identity.

- **Assignments** match by variable, routine and text (case, spacing and
  `.eq.`/`==` evened out), preferring the same conditions and loops. Where a
  match stands (same line or *moved*) and what surrounds it are separate
  answers. The surroundings are exactly one of `same`, `guards_changed`,
  `loops_changed`, `guards_and_loops_changed` or `not_determined`, and
  `matched_surroundings` adds up to the number matched. When one side repeats a statement more often than the other, which
  copy is new is not claimed.
- **An assignment whose text changed** is paired with its earlier self only if
  it is the one left unmatched for that variable in the routine on each side
  (`only_one_left`, an inference). If its condition changed too, it is in both
  the writers and the guards section, and `matched_by` keeps it out of the
  same-text counts. If several are left, nothing is paired: `unpaired` lists
  them where their conditions differ or are unknown.
- **Input records** match by their columns, then by how many columns they
  share. The report says which (`matched_by`).
- **Columns** pair by name and path, then their places are compared. *Reordered*
  means a column changed places with another that both versions read, and both
  ends are listed. A column pushed along by an insertion or removal is counted
  in `columns_shifted`, not listed. A column still at its old position is
  neither. *Replaced* means another variable stands in the same place between
  the columns both versions read. That may be a rename or a new meaning; the
  source does not say. `positions_changed` gives, value by value, what a data
  line filled and fills now.
- **A column read more than once** in a record is reported by all its positions
  (`repeated_column`). Which copy moved, came or went is not claimed.
- **Defaults** compare as values: `0.` and `0.0` are equal.
- **Operators** compare field by field, using the effects in
  `record_operators_experiment.md`.

## What it will not claim

- Each section is `compared`, `partial` or `not_compared`, with reasons. A
  section that was not compared is `null`, never an empty list. Different
  parsers are refused unless `--allow-parser-mismatch`, and are then `partial`.
- `not_comparable`: a version reads the file, but no columns can be derived.
- `link_not_determined`: the comparison behind a link is no longer visible for
  a reason other than its removal.
- `buffered`: the row is read into a character variable first. Its columns are
  tied to the file by inference.
- `possible_rename`: same reader or same default-name component. Two
  candidates means neither is chosen.
- `not_determined`: conditions on a packed line or in an unresolved routine,
  or an operator function whose control flow is not followed.
- Every downstream use carries the label `predicted, unverified`.

## Results

Old: SWAT+ 62.0.0 `de210d64`, fingerprint `5f9751bd...`. New: dev `5ed5c9b6`,
fingerprint `ce003d20...`. Both: parser `110c2a24`, index format 9. Measured
2026-12-22.

| | |
|---|---|
| Input files | 162 unchanged, 33 moved, 23 changed, 1 documentation only, 9 added, 4 removed, 2 possible renames, 9 not comparable |
| Assignments with the same text | 20,855: 12,713 on the same line, 8,142 on another |
| ... same line | 12,536 same conditions and loops, 65 changed, 112 not determined |
| ... another line | 7,238 same conditions and loops, 586 changed, 318 not determined |
| Assignments to shared variables | 1,302 added, 998 removed, 112 changed, 58 relocated |
| Conditions and loops | 202 distinct edits, around 651 assignments with the same text, 55 whose text also changed, 5 relocated and 66 calls; 432 not determined |
| Possible joint edits, not paired | 94 cases of several unmatched assignments to one variable in one routine |
| Operator functions | 7 added, 2 removed, 12 changed, 52 moved, 23 unchanged |
| Release against itself | no changes in any section |

**`plants.plt` is the case for doing this.** Dev reads each row as text and
then takes it apart, so an export of the layouts has no `plants.plt` at all.
Compared through the buffer, 56 or 57 columns are now 58, and values 28, 50
and 52 to 56 fill other variables (`usle_c` is now `lmf_mat`). A comment in dev's
`plant_parm_read.f90` says the same.

**The dataset check** ran on a private copy of `refdata/Ames_sub1`:

- `parameters.bsn`: both versions accept its row, yet values 6 and 7 now fill
  `pestgwfact` and `temp_decay` instead of `spcon` and `spexp`. Neither check
  alone shows it. The report calls this `silent`.
- `plants.plt`: 126 rows are read differently. DataSelector has no dev layout
  for it, so those rows were not checked against dev, and the report says so.
- `print.prt` changed; DataSelector does not count rows of that kind.
- `pesticide.pes` gained two columns, and the dataset names it but lacks it.

`scripts/check_comparison.py` recounts from the sidecars without the matching
code: 1,706 old and 2,214 new statement texts are in one version only. The
report has 1,656 and 2,164, and the other 50 on each side are one-line IFs
whose condition alone changed. All 32 files whose exported columns differ are
in the report. It also checks that the surroundings add up, that the 717
same-text and 60 joint condition changes are each listed once, and that the
changed positions of 131 records agree with the exported layouts.

**What an independent review corrected.** The first version called all 8,142
"only moved"; reported a swap of values 1 and 3 as 3 to 1 and 2 to 2 (37 of
120 orders of `time.sim` named a column that had not moved); left a condition
edited together with its assignment out of the guards section; and let the
dataset check join a report to other indexes. No column is reordered between
these two versions, so the input results above did not change.

## Caveats

- Same conditions and loops means the same text around the statement in its own
  routine. A changed caller, an earlier RETURN, CYCLE or EXIT, or another value
  in the same condition is not seen.
- Statements compare as text. Rewritten but equal arithmetic is a change.
- Not compared: output columns, FORMAT text, READ options, call arguments,
  writes through pointers or called routines, preprocessor and compiler
  settings.
- A record read by a routine that is handed the unit is not tied to its file.
  Dev reads `file.cio`'s weather paths that way, so they show as removed
  records with a note saying they may still be read.
- `source_commit` is the checkout's HEAD. Uncommitted edits show only in the
  fingerprint.
- "Rows read differently" counts every data line of a changed record. It does
  not say which rows would change a result.
- `check_inputs` does not judge `file.cio`, and matches files by default name.
