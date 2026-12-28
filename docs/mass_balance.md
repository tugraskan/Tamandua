# Following a pool through several routines

`python -m tamandua.index.mass_balance` starts at one SWAT+ routine, follows its
calls wherever a water, nitrogen, phosphorus or carbon pool can be reached, and
sets the changes beside the budget lines meant to record them.

It reads source only. **It never shows that mass is conserved, or that it is
not.** Every finding is a candidate, with the lines and values a run should show.

Code: `tamandua/index/mass_balance.py` (report, command),
`mass_balance_walk.py` (calls and names), `mass_balance_find.py` (pairs and
findings). Tests: `tests/test_mass_balance.py`. It uses the pinned source, name
lookup and call checks of the [verification pilots](verification_pilots_experiment.md)
and changes none of them. No facts format, MCP tool or packaged command changed.

## Use

```bash
python -m tamandua.index.mass_balance hru_control --pool soil1%mn%no3 --budget hnb_d \
    --only rsd_decomp --only nut_nminrl --facts swatplus-facts.json --source swatplus
```

From Python, `mass_balance(index, source, root, pool, budgets=(...), only=(...))`
in `tamandua.index.mass_balance` returns the same dictionary.

| Option | Meaning |
|---|---|
| `--pool`, `--budget` | a variable, a field path, or a whole record; `--budget` repeats |
| `--only` | enter only these routines below the root; repeats. List every level |
| `--module` | the module that declares the pool, when several do |
| `--max-depth`, `--max-fanout`, `--max-visits`, `--max-work` | limits on the walk: 8, 60, 200, 200,000 |
| `--section`, `--offset`, `--limit`, `--max-bytes` | one section, paging, and a cap on the whole answer (200,000) |

Exit status is 0 for any answer, `uncertain` included, and 2 for a bad request.
Facts that do not match the checkout give `uncertain` and no source lines.

## What it keeps apart

- **Call sites.** Each call reached one way is a *visit* with its own arguments.
  Two calls to one routine are never merged. Rows list the other visits.
- **Names.** Each value gets one name for the whole walk. A module variable
  becomes `module::name` whatever an import calls it. A dummy becomes the actual
  argument, by position or keyword. A local stays with its visit (`q#v3`), so two
  routines' `q` never match. `j = ihru` is followed when `j` is set only there.
- **Elements.** Layers `1` and `2`, or `k` and `k-1`, are different. Two loops'
  indices are `unknown`, and the row says so. So is any index assigned between the
  two lines: `k` and then `k-1` are one layer once `k` has gone up.
- **Branches.** `if`/`else`, `case`, and integer switches such as
  `cswat == 0` against `cswat == 2` rule out a pair, across calls too.
- **Fluxes.** A flux assigned again between two lines is not the same flux.
  `a*b` matches `b*a`, and number factors are kept as `coefficient`.
- **Units.** Compared as documented. Never converted.

## What it reports

`pairs` are a pool change and a budget line with one flux. `transfers` are one
flux leaving a variable and entering another. `findings` are:

| Finding | Meaning | Quiet when |
|---|---|---|
| `reset_after_update` | added to, later set to a literal | the reset comes first, or in another branch |
| `reset_each_pass` | set back in a loop that then adds to it | the reset is outside the loop |
| `overwritten_each_pass` | a budget set, not summed, in a loop | one pass only, such as `if (k == nly)` |
| `repeated_entry` | one flux added twice to what may be one element | another layer, branch or flux |
| `repeated_entry` with `repeats: budget` | one flux posted to one budget element more often than the pool moves it | another element, field, branch or flux; parts that add up; a second layer that also moves it |
| `repeated_in_loop` | a loop adds a flux nothing in it changes | the flux is used up or set again |
| `exit_between` | a guarded exit between pool and budget | no exit can separate them |
| `bounded_change` | the pool has a floor, the budget gets the whole flux | marked weaker if the flux was capped first |
| `conditions_differ` | one side has more conditions or loops | the flux was zeroed before both and is still 0 when a side is skipped |
| `no_budget_update` | no followed line posts this flux | a pair exists |
| `budget_without_pool` | a named budget field posts a flux no pool change uses | a pair exists |
| `old_value_replaced`, `reset`, `clamped` | the amount moved is not written | |

`conditions_differ` stays quiet only if nothing can undo the zero. An assignment,
an unfollowed call or a moved index counts, unless it needs the same branch as the
skipped line. Otherwise the row gives `zeroed_at` and `may_change_after_zero`.

For a budget posted twice, `times_posted` and `times_moved` count the flux, number
factors included. The check stays silent if no followed pool line uses the flux, or
if the pool moves it in a loop that the posts are not in.

`no_budget_update` says only that no *matching* line was found. The flux may be
posted in another form. `walk_was_cut` marks one from an incomplete walk.

## Walkthrough: residue nitrogen, `cswat = 0`

The command under **Use**, on SWAT+ dev `b47b6ff`. `hru_control` calls
`rsd_decomp`, then `nut_nminrl`, in one branch (`hru_control.f90:388`).

1. `rsd_decomp.f90:120` adds `.8 * decomp%n` to layer 1 nitrate, and line 126
   posts the same flux to `hnb_d(j)%rsd_nitorg_n`. That is a pair.
2. `nut_nminrl.f90:87` then sets `hnb_d(j)%rsd_nitorg_n = 0.` The tool shows both
   `j`s are `ihru`, no followed line reads the total in between, and no
   unfollowed call stands between them: `reset_after_update`. Line 88 does the
   same to phosphorus.
3. `nut_nminrl.f90:189` adds `.8 * decomp%n` for each layer and nothing posts it:
   `no_budget_update`. This `decomp` was set again, so it is not paired with
   the budget line in `rsd_decomp`.
4. `nut_nminrl.f90:203` takes `wdn` with a floor of 0.0001, and line 205 posts
   all of `wdn`: `bounded_change`. The pool line has one more condition, but
   line 196 zeroes `wdn` first, so there is no `conditions_differ`.

If this is right, printed `rsd_nitorg_n` is 0 on days that residue decomposed.
To check, watch `hnb_d(j)%rsd_nitorg_n` at `rsd_decomp.f90:126` and
`nut_nminrl.f90:87` for one HRU on one day above 0 degrees.

## Other candidates on dev `b47b6ff`

I read each cited line. None was run.

| Pool | Candidate |
|---|---|
| Nitrogen, phosphorus | `pl_nup.f90:64` and `pl_pup.f90:53` zero uptake for every plant in the loop at `pl_grow.f90:27`, four routines deep. `hru_control.f90:141` already zeroes nitrogen uptake once a day |
| Phosphorus | `nut_pminrl2.f90:159` changes labile P only below 10,000; line 166 posts the flux regardless |
| Carbon | `cbn_zhang2.f90:949` sets `rsd_rootdecay_c` for each layer below the first, so only the last layer that ran remains. Line 945 looks alike but is guarded by `k == 1` and is not reported |
| Water | `swr_percmain.f90:100` adds septic inflow again on each pass of the loop at 88. `slug` is 1000 mm, so a second pass should be rare |

Two candidates that look harmless. `swr_percmain.f90:116` takes `sepday` from every
layer with excess water, but line 122 posts it only for the bottom layer. Above that,
line 94 adds it to the next layer. Also, `swr_percmain.f90:145` zeroes `qtile` after
line 125 added `lyrtile`. In the routines read, `lyrtile` is only ever set to 0.

## Measured

Python 3.11, one machine, whole command including loading facts and proving the
source. Default page limits.

| Command | Visits | Time | Answer |
|---|---|---|---|
| Nitrogen walkthrough | 3 | 4.6 s | 30 KB |
| Water, `swr_percmain`, three budgets | 7 | 4.3 s | 53 KB |
| Phosphorus, `nut_pminrl` and `nut_pminrl2` | 3 | 4.8 s | 28 KB |
| Carbon, with a `contains` routine | 5 | 5.1 s | 22 KB |
| All of `hru_control`, nitrate | 99 | 10.4 s | 88 KB |
| The same, `--section findings --limit 5` | 99 | 8.6 s | 17 KB |

The full nitrate walk gives 37 findings, 21 of them `no_budget_update`. Start
with a small `--only`, or with `--section findings`. The share of findings that
are real errors was **not measured**.

## Limits

- Order is the order of the text. Which branch or pass ran is not known.
- An index is checked only between the two lines. Layers `k` and `k-1` in one loop
  pass are different, though the next pass may reach the same layer.
- Opposite tests on real numbers, such as `x > 1` and `x <= 1` in two separate
  `if`s, are not seen as exclusive. An `else` is.
- Two running totals that move the same way as the pool can hide a second post.
- `ihru` as a subscript is assumed to hold still unless a followed routine sets it.
- `a*(b+c)` does not match `a*b + a*c`, and a flux summed first and posted later
  is not matched. `pl_fert` adds fertilizer by layer and posts one total, so its
  additions read `no_budget_update`.
- A pool rebuilt from a fraction of itself plus something else, as in the tillage
  routines, is `old_value_replaced`: the amount moved is not worked out.
- Pointers, `associate`, `equivalence`, `common`, `where`, generic and type-bound
  calls are not interpreted. Those met on the way are gaps, except `where`.
- An unfollowed routine is judged by the spelling of what it assigns. A change it
  makes through a pointer is missed.
- A whole-record assignment is read as acting on the one component. A `gaps` row
  says when the operator is not shown to set it on every path.
- A flux variable changed by a function through its arguments may be missed.
- Channel, reservoir and aquifer routines ran without errors on 7 examples but
  their findings were not reviewed in detail.
- Investigator was not called, so the `inspect` pointers are untested against it.

## Repeat the checks

```bash
export SWATPLUS_REFERENCE_CORPUS=/path/to/swatplus-reference-corpus   # 110c2a2
export TAMANDUA_DEV_SOURCE=/path/to/swatplus                          # dev b47b6ff
export TAMANDUA_DEV_FACTS=/path/to/swatplus-facts.json                # built from it
python -m pytest -q -rs tests/test_mass_balance.py
```

Without these, the tests that need them are skipped. Check the skip summary.
