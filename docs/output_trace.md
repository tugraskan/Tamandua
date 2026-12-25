# From a printed column to the computations behind it

`output_column` says which `WRITE` item stands under a label. This goes on from
there: which statements can have set that value, what they compute it from, and
so on back to an input file, a constant or a declared default.

```bash
python -m tamandua.index.output_trace hru_nb_day.txt --column denit \
    --source /path/to/swatplus --facts /path/to/swatplus-facts.json
```

From Python: `trace_output(index, source, file, column, position)`, and
`trace_value(index, source, "file.f90:line", "variable")` to start anywhere.

It adds no parser and no facts. It reads `output_columns.py` for the label,
`operators.py` and `operator_effects.py` for arithmetic on whole records,
`names.py` for what a name stands for in a routine, `claims.py` and `follow.py`
for calls and arguments, and `layouts.py` for the place in an input file. It
needs the checkout the facts were built from, and refuses one whose fingerprint
differs, since which `hnb_d` a routine means is only settled by the source.

## Reading an answer

| Section | Holds |
|---|---|
| `mapping` | the label, its position, the printed unit, how sure the mapping is |
| `roots` | each `WRITE`, its guards, and the nodes it prints |
| `nodes` | one value where it is read, its declaration, and `set_by` |
| `steps` | one statement that sets a value: role, signed terms, factors, guards |
| `inputs` | input file, column position and `READ` line |
| `ends` | constants, declared defaults, and terms that could not be read |
| `frontier` | what was not followed, why, and how to continue |
| `gaps` | names, statements and arguments that could not be settled |
| `dropped` | assignments ruled out, by reason, with their lines |

**Role** is what a statement does to the value: `reset` (to zero), `constant`,
`copy`, `unchanged`, `accumulate`, `scale` (its own value times or over
something), `set`, `update` (its own value used another way), `input`,
`argument`, `call`, `pointer`, `io_answer`, `loop_index`, `declared_default`,
`parameter`, or `unresolved`.

**Link** is how sure it is that this statement supplied the value.

- `proven`: whenever the read runs, this assignment ran last. Same routine, same
  element, always executed before the read, nothing in between that can set it.
  An argument is proven when only one call can have passed it.
- `candidate`: it may have. `doubts` says what is missing.

`proven` is about the source. It does not say that a run got there, and nothing
here gives a value.

An assignment is dropped only on evidence: `overwritten`, `other_element`
(different literal subscripts), `other_branch`, `not_kept` (an unsaved local),
or `other_variable` (same spelling, another declaration).

**Units** are the text of the declaration comments. `units_differ` says that two
texts differ, such as `kg/ha` and `kg N/ha`. It is not a finding, and nothing is
converted. Factors stay in the term (`* 0.01`, `/ time%yrs_prt`), and a term with
factors is not compared.

**Time periods** come from the guards. `period_tests` names each test on the
calendar with its own documented meaning, `time%end_mo`: "set to 1 if end of
month". The letters in `hnb_m` or `_yr` are never used.

## Bounds

| Option | Default | Limits |
|---|---|---|
| `--depth` | 6 | statements back from the `WRITE` |
| `--writers` | 6 | definitions followed for each value |
| `--steps` | 60 | statements in all |
| `--limit`, `--section`, `--offset` | 20 rows | rows returned; `counts` gives totals and `next_offset` |
| `--max-bytes` | 100,000 | rows are halved until the answer fits |

Strong links are followed first. `status` is `traced` when nothing was left out
and `bounded` otherwise. Each `frontier` row has a `continue` block to pass on:

```bash
python -m tamandua.index.output_trace --at cbn_zhang2.f90:439 \
    --variable "soil1(j)%mn(k)%no3" --skip-writers 6 \
    --depth 1 --writers 100 --limit 100 --source ... --facts ...
```

A continuation starts without the call it was reached through (`continue_loses`),
so it considers every caller. A guard is traced the same way: pass its line and
the variable it tests.

A label that is ambiguous between columns, unresolved or not found is not traced;
the answer is then the one `output_column` gives. If the label names another item
than the one printed, or several writes print different items, each printed item
is traced and `gaps` says so.

## Worked examples

SWAT+ dev `b47b6ff`, facts format 11, parser `110c2a2`, default bounds, measured
2026-12-24 on one Windows machine. **Nothing was run in SWAT+.**

| Column | Time | Answer | Steps | Proven / candidate | Left in `frontier` |
|---|---|---|---|---|---|
| `hru_nb_day.txt` `denit` | 5.9 s | 47,504 B | 60 | 19 / 68 | 32 |
| `hru_nb_yr.txt` `denit` | 6.0 s | 45,947 B | 60 | 13 / 76 | 38 |
| `hru_nb_aa.txt` `denit` | 5.2 s | 40,996 B | 60 | 10 / 87 | 11 |
| `hru_wb_day.txt` `surq_gen` | 6.9 s | 50,952 B | 60 | 7 / 96 | 50 |
| `hru_wb_mon.txt` `perc` | 5.7 s | 44,752 B | 60 | 9 / 80 | 51 |
| `basin_wb_yr.txt` `surq_gen` | 5.0 s | 37,429 B | 25 | 5 / 30 | 12 |

`--section steps --limit 5` on the first gives 4,787 B in the same time. Most of
the time goes into hashing the tree and settling names, not into the walk.

### Daily denitrification, `hru_nb_day.txt` `denit`

`hnb_d(j)%denit`, printed at `hru_output.f90:73`. Two routines add to it,
`nut_nminrl.f90:205` and `cbn_zhang2.f90:444`, both `+ wdn`. Four statements
zero it: `hru_control.f90:144`, `nut_nminrl.f90:86`, `cbn_rsd_transfer.f90:64`
and `cbn_surfrsd_decomp.f90:66`. Seen from the print all six are candidates,
because the order of calls is not followed. Inside `nut_nminrl` the earlier value
comes only from its own reset at 86 or an earlier layer at 205; the other four
are dropped as overwritten.

`wdn` is `soil1(j)%mn(k)%no3 * (1.-Exp(-bsn_prm%cdn * cdg * soil1(j)%cbn(k) / 100.))`
at `nut_nminrl.f90:199`, or zero. `cdn` is column 23 of `parameters.bsn`. `cdg`
goes back through proven links to `soil(j)%phys(kk)%tmp` at line 106.

It stops at:

- `soil1(j)%mn(k)%no3`: 38 more writers, by the limit of 6. All of them are listed
  by the continuation above.
- `soil(j)%phys(k)%tmp`: 3 more writers, by the same limit.
- 29 other values, by the limit of 60 steps.

### A year and an average year

`hru_nb_yr.txt` `denit`: `hnb_y` gains `hnb_m` at `hru_output.f90:103` when
`time%end_mo` is 1, and `hnb_m` gains `hnb_d` at 41 on every call. Both go through
`hruout_nutbal_add`, whose line for `denit` is cited. `hnb_y` is reset at
`time_control.f90:329`. From `hnb_d` on it is the daily trace, and it stops mostly
on depth (33 values) with `no3` stopped by its writers.

`hru_nb_aa.txt` `denit`: `hnb_a` is divided by `time%yrs_prt` at 264 when
`time%end_sim` is 1. The divisor is itself traced, to `time.sim` and `print.prt`.
It stops at depth for six values and at the step limit for four.

### Hydrology

`hru_wb_day.txt` `surq_gen` is a copy of `qday` (`hru_control.f90:736`), which can
hold wetland outflow added at 629, or what `sq_surfst`, `surface` and others left
in it. It stops at 12 values with more than six writers, `ht2%flo` (32 more) and
`surfq(j)` among them, and at 36 for the step limit.

`hru_wb_mon.txt` `perc` shows an operator that does not do what its symbol says:
`hwb_m(j) = hwb_m(j) // const` averages some fields and carries `perc` as it is,
so its role is `unchanged`. The month is a sum. Below it come `hwb_d(j)%perc`,
`sepbtm(j)` and its resets and additions. It stops at depth for 45 values.

`basin_wb_yr.txt` `surq_gen` splits in two at the basin: full HRUs
(`basin_output.f90:34`) and simple ones (51), each times `const`.

## How it was checked

- `tests/test_output_trace.py`: 46 tests on a small model and, when
  `TAMANDUA_TRACE_SOURCE` and `TAMANDUA_TRACE_FACTS` are set, on real SWAT+.
- `tests/test_output_trace_oracle.py` writes random routines as Fortran and as a
  tree that Python executes, then compares. Every assignment that really supplied
  a value must be listed, and a `proven` one must be the only one that ever did.
  60 routines run by default; 750 more over three seeds also passed. Breaking the
  logic on purpose in four ways made it fail each time.
- One random column from each of 461 dev output tables, at small bounds: no
  crash, and every cited statement stands on its cited line.

The random programs cover scalars, literal and variable subscripts, loops,
branches, `exit`, `cycle`, `return`, module variables and calls without
arguments. They do not cover arguments, records, pointers or operators; those
rest on the small model. The generator was written alongside the tracer, so a
misunderstanding shared by both would not show.

## What it does not do

- Order calls between routines, evaluate guards, or combine them. `cbn_zhang2`
  and `nut_nminrl` may exclude each other by a switch; both are listed.
- Trace the variables a guard tests, unless asked.
- See that the two branches of an `if` together replace an earlier value. All
  three stay candidates.
- Resolve two arguments naming one variable, `ENTRY`, `EQUIVALENCE` or `COMMON`.
  In a routine with a jump, nothing is proven.
- Tell array elements apart unless both subscripts are literal numbers, or say
  which element of an array a column prints.
- Enter a record operator called inside another operator function when that
  function has branches. It is an `unresolved_term` with the lines.
- Fall back to a facts file alone, without the source.

`pointers` hands over: to Investigator the commit, the fingerprint and up to 12
lines to watch, and to DataSelector the input files reached. Neither is called.
No MCP tool exposes this yet.
