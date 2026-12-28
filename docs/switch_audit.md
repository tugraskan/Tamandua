# Auditing the basin switches

`swatplus-verify audit` lists every field of `bsn_cc`, says which ones the
source shows to be switches, and follows one switch into the branches it
controls. It reads source only. **Nothing was run**, no manual was read, and no
dataset was opened.

Code: `tamandua/index/switch_audit.py` (inventory and detail),
`switch_branches.py` (which values lead into a branch, and what the branch
holds). Both use the evidence `switches.py` already gathers. Tests:
`tests/test_switch_audit.py`. No facts format, MCP tool or default changed, and
`swatplus-verify switch` gives the same output as before.

## Use

```bash
swatplus-verify audit --source swatplus --facts swatplus-facts.json --format text
swatplus-verify audit pet gampt --source swatplus --facts swatplus-facts.json
swatplus-verify audit cswat --detail --at hru_control.f90:396 --source swatplus --facts swatplus-facts.json
swatplus-verify audit gampt --detail --section branches --limit 50 --source swatplus --facts swatplus-facts.json
```

Without an install, use `python -m tamandua.index.verify_cli audit ...`. The
answer is JSON unless `--format text` is given. `--record` and `--module` choose
another control record. From Python, import `switch_audit` and `switch_detail`
from `tamandua.index.switch_audit`.

`--at` takes the `file:line` of a test. The first line of an `if` or `select`
gives every branch; the line of an `else` or `case` gives that branch only.
Sections are cut to `--limit` rows (20 by default, 500 at most), each with its
total. `next` holds complete commands for the rows left out. Source that does
not match the facts gives `uncertain` and no rows.

## What counts as a switch

| Group | Rule | SWAT+ dev |
|---|---|---|
| `documented_and_tested` | coded options in the comment, and a comparison with a whole number | 16 |
| `documented_only` | coded options, no such comparison | 0 |
| `tested_only` | no coded options, but `==`, `/=` or a `case` names a value | 1 (`nam1`) |
| unclassified | neither; the reason is given | 6 (`deg`, `wq`, `cn`, `cfac`, `sed_ch`, `smax`) |
| excluded | not a single integer | 3 (`petfile`, `wwqfile`, `atmo`) |

That is all 26 fields, 23 of them integers. The six unclassified fields are
read from `codes.bsn` and no other direct use was found; their comments say "not
used". An integer tested only with `<` or `>` would also be unclassified.

Each switch row keeps these apart: the declared default, the options in the
comment, each comparison with its relation, assignments, the input statement,
differences, and unknowns. A comparison under `.not.` is marked `negated`, in an
`if` or a `do while` alike.

When a `case` is not a whole number, such as `case (on)`, the missing default is
still reported, but the values without a case are not known. The row then says
`coverage: uncertain`, `known_values_without_a_case` is `null`,
`unresolved_cases` cites each such case, and `values_no_literal_case_selects`
lists the values that only the unresolved cases could take.
`documented_not_named_in_a_test` is marked `uncertain` in the same way when any
test of the switch was not resolved, with the places in `unresolved_at`. A
named constant is not looked up.

## Reading a branch

- `enters_when`: these values are enough, whatever the other terms are.
- `possible_when`: these values do not rule the branch out.

`if (surfq(j) > 0. .and. bsn_cc%crk == 1)` has no value that is enough on its
own, and is possible only for 1. `if (bsn_cc%gampt > 0)` is entered for "1 or
more"; it is never reported as a test for code 0 or 1. An `else` takes account of
every test before it. Both fields assume control reaches the construct; the
tests around it are listed under `guards`.

`guarded` lists each call, assignment, I/O statement and jump written inside the
branch, with the tests and loops between it and the branch under `within`.
`can_skip_what_follows` marks a branch holding a `return`, `stop` or similar.

## Five switches on SWAT+ dev

Source `b47b6ff`, facts format 11, parser `110c2a2`. "Controls" means what is
written in the branch, not what a run did.

### `pet`, default 0

| Value | Where | What the branch holds |
|---|---|---|
| 0, 1, 2 | `et_pot.f90:117`, `:150`, `:259` | the three documented methods; each sets `pet_day` |
| 3 | `et_pot.f90:273` | takes `pet_day` from the weather record |
| 3 | `basin_read_cc.f90:30` | opens `pet.cli` and reads its first lines |
| any except 1 | `et_act.f90:113` | sets `ep_max` from `pet` and leaf area, if `pet > 1.0e-6` |

**3 is tested but not in the option list.** The `select case` has no default, so
any other value sets no `pet_day` there.

### `gampt`, default 0

| Value | Where | What the branch holds |
|---|---|---|
| 0 / any other | `sq_volq.f90:23` / `:25` | `sq_daycn` / `sq_greenampt` |
| 0 / any other | `sq_surfst.f90:45` / `:50` | daily / sub-daily surface storage |
| 1 or more | `ero_ovrsed.f90:133` | splash and overland erosion, 39 assignments |
| 1 | `hru_control.f90:262` | `sq_canopyint` |
| 1 / any other | `hru_hyds.f90:195` / `:219` | sub-daily hydrograph from `hhsurfq` / `flow_hyd_ru_hru`, if `time%step > 1` |
| 1 | `ru_control.f90:230` | sums sub-daily flow; also needs `time%step > 1` |
| 0 | `ru_control.f90:309` | `flow_hyd_ru_hru`; also needs `time%step > 1` |

No differences. The tests do not agree on values other than 0 and 1: a 2 would
reach `sq_greenampt` but not `sq_canopyint`. Only 0 and 1 are documented.

### `nostress`, default 0

Both tests are in `pl_biomass_gro.f90`, inside a test on `phuacc`. At line 107,
1 sets six stress factors to 1: `strsw`, `strst`, `strsn`, `strsp`, `strsa` and
`strss`. At line 117, 2 sets only `strsn` and `strsp`. No test names 0, which
fits its meaning, "all stresses applied": neither branch is taken.

### `crk`, default 0

| Value | Where | What the branch holds |
|---|---|---|
| 1 | `hru_control.f90:303` | `sq_crackvol` |
| 1 | `surface.f90:53` | `sq_crackflow`; also needs `surfq(j) > 0.`, inside `precip_eff > 0.1` |
| 1 | `swr_percmain.f90:80` | `swr_percmacro`, then takes `sepcrktot` from `sepday` |

The comment lists only 1, so the default 0 is reported as not documented. That is
a gap in the comment, not a fault in the model.

### `cswat`, default 0

47 tests in 19 routines, 56 branches, 289 guarded statements. Examples:

| Value | Where | What the branch holds |
|---|---|---|
| 0 | `hru_control.f90:388` | `rsd_decomp`, `nut_nminrl` |
| 2 | `hru_control.f90:396` | `mgt_biomix` (one more test), `cbn_surfrsd_decomp`, `cbn_rsd_transfer`, `cbn_zhang2` |
| 0; 2 | `hru_control.f90:530`; `:535` | `nut_orgn`; `nut_orgnc2` |
| 2 / any other | `mgt_sched.f90:346` / `:348` | `mgt_newtillmix_cswat1` / `mgt_newtillmix_cswat0` |
| any except 2 | `carbon_bsn_read.f90:47` | `return`, so the rest of the routine is skipped |

The comment describes each code twice, and **no test names 1**, which it calls
"reserved, not implemented". Five `select case` blocks have no case for 1. In the
source, a 1 would take the `_cswat0` tillage call but neither of the
decomposition branches at `hru_control.f90:388` and `:396`.

### Elsewhere

`nam1` is commented "not used", but `plant_parm_read.f90:77` and
`soil_plant_init.f90:46` read it to choose an input layout.

## Checks

| | |
|---|---|
| Sites found, against a separate text search of comment-free source | same lines for all 26 fields, including 47 for `cswat` and 49 for `gwflow` |
| `switch` output for the 26 fields, before and after | byte-identical |
| Branches compared with the source by eye | every one for `pet`, `gampt`, `nostress` and `crk`; for `cswat` a sample, not all 56 |
| Audit and `switch` output on dev after the 28 December fixes below | byte-identical for the inventory (JSON and text) and for `--detail` and `switch` on `pet`, `gampt`, `nostress`, `crk`, `cswat`, `gwflow` and `nam1` |
| Full test suite, 28 December 2026 | 908 passed, 1 skipped (`SWATPLUS_DATASELECTOR` not set) |

An independent review found two wrong statements, both on made-up source and both
fixed on 28 December: a value was said to have no case although a named constant
might be it, and `do while (.not. (mode == 3))` was summarised as `== 3`.
`in_range_at` also ignored `.not.`, and was fixed with them.

The text search covers names written `bsn_cc%...`; renamed imports are covered by
the tests. Times are medians of three runs on one Windows machine, including
start-up. Sizes are bytes on standard output.

| Request | Time | Size |
|---|---|---|
| Full inventory, JSON | 4.7 s | 35,769 |
| Full inventory, text | 4.8 s | 15,858 |
| `pet gampt` only | 2.7 s | 5,697 |
| `cswat --detail`, first 20 rows of each section | 3.7 s | 44,551 |
| `cswat --detail --at hru_control.f90:396` | 3.9 s | 9,752 |

Most of the inventory's time is a text search for module definitions in
`names.py`, which the pilots share; it was left alone. Paths in the `next`
commands add to the size.

## Limits

- Differences are places to look. A documented value no test names may still work
  through an `else` or a skipped `if`.
- Options come from the comment on the declaration, in the forms `0 = text`,
  `0: text`, `= 0 text`, or `0 text` when several lines start that way. Anything
  else is missed, and a line starting with one stray number is listed as unknown.
- `switch` reads one option per line, so for `gampt` and `gwflow` it reports 1 as
  undocumented, and for `cswat` it finds no options. The audit reads them. `switch`
  was kept as it was; use the audit for those three. It also still lists a value as
  having no case when a `case` is a named constant.
- `negated` counts `.not.` only. `(mode == 3) .eqv. .false.` is summarised as `== 3`;
  `enters_when` leaves it open.
- Terms are treated as independent. `x .and. .not. x` is not seen to be impossible,
  and the switch is assumed not to change between a test and a nested one.
- Not worked out, and listed under `unknowns`: `do while`, a `select` on an
  expression, comparisons with variables or named constants, constructs sharing a
  line with another statement, and routines with preprocessor lines.
- `WHERE` and `FORALL` masks are not shown as tests; a statement after one in the
  branch says so. Functions called in an expression are not listed as calls.
- Copies of a switch, and a switch passed as an argument, are not followed.
- What a dataset sets is for DataSelector, and which branch ran is for
  Investigator. Neither was called.
