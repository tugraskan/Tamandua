# Tracing a printed column back to code

**Question.** Given a column of an output file, `denit` in `hru_nb_day.txt`,
can the facts say which Fortran value is printed there, in what unit, and by
which statement, without guessing where the source does not settle it?

**Answer.** Yes for most tables. On SWAT+ 62.0.0, 469 of 730 written files read
as tables, and 12,848 of their 14,981 columns resolve to one item. The rest are
reported as ambiguous (219), as a label over another item (126) or as unresolved
with a reason (1,788). Wherever a character position is predicted for a row
gfortran could reproduce, gfortran prints the value there.

Code: `tamandua/index/output_formats.py` (formats and layout),
`output_columns.py` (the trace), `output_columns_cli.py` (`swatplus-columns`).
Recount: `scripts/check_output_columns.py`.

## Use

```bash
swatplus-columns hru_nb_day.txt --column denit
swatplus-columns basin_sd_chamorph_aa.txt --column deg_btm --position 23
swatplus-columns hru_nb_day.txt                            # every column, one row each
swatplus-columns hru_nb_day.txt --column denit --check run/hru_nb_day.txt
swatplus-columns ... --facts swatplus-facts.json --out answer.json
```

The MCP tool is `output_column`, with `file`, `column`, `position` and `check`.
From Python: `output_column(index, file, column, position, check)`. All three
return the same JSON. The exit status is 0 for any answer, 1 when the facts
hold nothing for that file or label, 2 for bad input.

## How a column is placed

Nothing in the source joins a label to a value. The label is the default text of
one record's component, the value a component of another, printed in another
routine. They are joined by position:

1. The header record is expanded to the text each component prints. A header
   variable that anything assigns is not trusted to hold its default.
2. Each `write` of a data row is expanded item by item through derived types.
3. The row's `FORMAT` places each value. A list-directed header is a leading
   blank, then character values with nothing between them.
4. Item *n* of the row is the candidate for label *n*. It is accepted only with
   support: the label's characters lie over that value, the fields are
   comma-separated, the rows have the same number of fields, or the names agree.

Names are a check. They never move a column.

| Status | Meaning |
|---|---|
| `resolved` | one item, and its place is supported |
| `ambiguous` | several columns print this label, or different writes print different items here |
| `label_conflict` | the place is certain, and the label names another item of the row |
| `unresolved` | the place is not settled; `reason` says why and `candidates` are not answers |
| `not_found` | no header row in the facts prints that label |

`resolved` settles which item is printed, not that the label describes it. A
shifted label that names no other item in the row stays `resolved`, with
`name: differs` and a note: in `recall_aa.csv`, `yr` is printed over `ob%name`
and `type` over `rec_a%flo`. Read the name check and the field counts too.

`printed_unit` is the text of the units row, with its own line. `declared_unit`
is the comment beside the field. They are never merged, and often differ.
`split_on_blanks` says whether a reader that splits on blanks finds the column
at that position. A name that prints blank or as two words moves it.

## Worked examples (62.0.0, `de210d6`)

**Ordinary table.** `hru_nb_day.txt`, `denit`: resolved, position 15.

| | |
|---|---|
| Printed by | `hru_output.f90:75`, item `hnb_d(j)`, field `hnb_d%denit` |
| Format | `hru_output.f90:342`, characters 150-166 |
| Declared | `output_landscape_module.f90:90`, `kg N/ha`, "nitrogen lost from nitrate pool by denitrification" |
| Header | `output_landscape_init.f90:105`, characters 162-166 |
| Printed unit | `kgha`, `output_landscape_init.f90:106` |

**Repeated label.** `basin_sd_chamorph_aa.txt` prints `deg_btm` twice, so the
label alone is `ambiguous`. Position 17 is `bchsd_a%deg_btm`, printed in `tons`.
Position 23 is `bchsd_a%deg_btm_m`, printed in `m`.

**Width set at run time.** `reservoir_salt_day.csv`, `so4_in`: unresolved. The
row prints `(ressalt_d(j)%salt(isalt)%inflow, isalt=1,...)`, one value per salt
ion in the run, so nothing from there on has a known position. The columns
before it still resolve.

**Label over another item.** `aquifer_day.txt`, `orgn`: the header record has no
component for `cbn`, so `orgn` is printed over `aqu_d%cbn` (organic carbon, in
percent), and `orgp` over `aqu_d%orgn`.

## Checked against a compiler

`scripts/check_output_columns.py` writes a program that prints each header and
row with the same format and types, each value being its own number in the row,
and compares the characters. gfortran 12.2:

| | 62.0.0 | dev `5ed5c9b` |
|---|---|---|
| Files read as a table / not | 469 / 261 | 529 / 258 |
| Columns resolved | 12,848 | 13,978 |
| Ambiguous, conflict, unresolved | 219, 126, 1,788 | 183, 223, 1,779 |
| Distinct rows compared | 288 | 335 |
| Rows that agree | **288** | **335** |
| Values found where predicted | 5,664 | 6,168 |
| Values with no predicted position | 555 | 774 |
| Rows not compared | 100 | 96 |

Rows not compared hold a list sized at run time, an expression whose type the
facts do not give, or a header inside a `FORMAT`. This checks layout, not SWAT+:
no model was built or run, and Intel ifx was not tried.

## Checked against real files

`--check` reads the first 40 lines of an actual file and reports them under
`measured`. The reference runs in `refdata/Ames_sub1` came from an older build
(`2024.61.0.1-33`). Where a header did not change since, it matches the
predicted text exactly, `basin_sd_chamorph_aa.txt` included. Where it did, the
difference is reported and no value is read: `hru_nb_aa.txt` there prints
`puptake` before `nuptake`, and 62.0.0 prints them the other way round.

`first_value` is given only when the file earns it. Otherwise `row` says why
not, and the static answer above it is unchanged. Nothing is repaired.

1. The header line is the one this source prints.
2. The line under it is the units row this source prints. `units_row` is
   `matches`, `differs`, `blank`, `missing`, `not known`, or `none in source`
   for a table without one. Only `matches` is passed over; only
   `none in source` lets data start directly under the header.
3. The whole next line is one that `WRITE` could have printed, not only the
   field asked for, because one value out of place moves those after it. A
   fixed-width row must have the exact length, the format's own text between
   the values, and every number ending at the edge of its field with the digits
   its descriptor prints. Text must start at the left edge or be blank. A
   comma-separated row must have the exact number of fields, each of its item's
   type.
4. Every write tied to the file accepts the line and gives the same value.

Widths count bytes, as Fortran does. Asterisks anywhere in the row withhold the
value. `NaN` or `Infinity` does so only in the column asked for.

`scripts/check_output_rows.py` printed 109 distinct rows on 62.0.0 and 119 on dev with gfortran and
damaged each one. Of the undamaged rows, 107 and 116 are read; the others (2 and 3) are
messages, not tables, printed without fixed widths. Every shift of 1 to 40 characters either way was
refused, cut or padded back to length included, as was every malformed number
and every missing comma-separated field.

What the check cannot see:

- One valid number put in place of another. This includes a value printed twice
  among numbers of the same width and type, with the end of the row cut to the
  exact length, and an integer that lost its last digit and is still
  right-justified.
- Text in place of other text. Where two text columns stand last, losing one
  leaves a row the format could print.
- A comma-separated text value shorter than its declared length is accepted
  unless it is empty or looks like a number. A `G0.6` number is checked for
  type and shape, not for having six digits.
- Rows that cannot be checked whole give no value: list-directed (`*`) rows,
  lists sized at run time, fixed-width `G`, `EN` and `EX` fields, and formats with a
  scale factor. Trailing blanks trimmed by another program do the same.

No Ames file has both an unchanged header and a data row in a checkable format,
so rows were checked against gfortran's output and not a model run.

## Labels over another item

Each is a place to read, found by position and name. None was confirmed with a
run or reported upstream.

| Files | What the source shows |
|---|---|
| `aquifer_*`, `basin_aqu_*` | `orgn` over `cbn`: the header record lacks that component |
| `basin_psc_*.csv` | a blank fifth label, so every later label is one field late |
| `recall_aa.csv` | the write at `recall_output.f90:60` leaves out the year |
| `hydin_yr.csv` | labels and values are one field apart from position 7 |
| `hru_org_allo_vars.csv` | six labels are in another order than the record |

A label that matches no item is not a conflict. It is resolved with a note that
the names differ, as `orgp` over `aqu_d%orgn`.

## What format 10 adds

One optional section, `output`: the format of each `write` (4,589 on 62.0.0),
the unit numbers opened as more than one output file, and the type names
declared in more than one module. The base facts grow 1.6% (170,526 bytes). Every
other section is identical to format 9. Older facts still load, and this tool
says they cannot answer.

Two of these exist to stop wrong answers. Unit 4814 is opened as both
`channel_sd_subday.csv` and `sd_chanbud_yr.csv`, so a write on it is tied to
neither. `salt_balance` and three other type names are declared in two modules
and the facts keep one, so a variable from the other module is not expanded.

## Limits

- Static evidence. A `write` in the source may never run.
- 261 files are not read as tables: run logs, files with labels built at run
  time, and salt and constituent files whose legend hides the header.
- A file whose name or unit is chosen at run time is not tied to its writes.
- Rows built with `advance='no'` are not assembled.
- A number too wide for its field prints asterisks. List-directed numbers have
  no predicted width.
- Whether the printed unit is right for the value is not judged.
