# Four verification pilots

On 23 December 2026, an independent recheck cleared three incorrect answers
in the experimental `swatplus-verify` command. The command checks call citations,
switch settings, parameter paths and possible links between a pool and its budget.

Code: `tamandua/index/pinned.py` (source proven to match the facts),
`names.py` (what a name stands for), `claims.py`, `switches.py`, `follow.py`, `verify_cli.py`. Tests:
`tests/test_verification.py`. Recount: `scripts/check_verification.py`. It reads
existing format 10 facts, so no format changed and nothing was rebuilt. No MCP
tool or default changed.

## Use

```bash
swatplus-verify call hru_control et_pot hru_control.f90:297 --source swatplus --out call.json
swatplus-verify recheck call.json --facts new/swatplus-facts.json --source new/swatplus
swatplus-verify switch bsn_cc%pet --source swatplus
swatplus-verify follow pl_fert --dummy frt_kg --budget fertn --source swatplus
swatplus-verify follow nut_nminrl --variable soil1%mn%no3 --budget hnb_d --source swatplus
```

Without an install: `python -m tamandua.index.verify_cli ...`. From Python:
`check_call`, `recheck_call`, `switch_report` and `follow_call` in
`tamandua.index` return the same dictionaries. `--facts` defaults to the
bundled release, so `--source` must then be SWAT+ 62.0.0.

Exit status is 0 for any answer, `uncertain` included, and 2 for a bad request.
Read `status`, not the exit code.

**Source is proven before it is quoted.** The checkout is read once, those bytes
are hashed, and the fingerprint must equal the one in the facts. Otherwise the
answer is `uncertain` and no line is shown. A file name in a claim or citation
is only compared with names already read; it is never opened. A source file that
links outside the checkout stops the read.

## What a name stands for

The first version matched spelling. The review showed three ways that is wrong:
`nuts` was said to share `bsn_cc%pet`, which it cannot see; `call pay` after
`use second, only: pay => pay_more` was traced to an unrelated `pay`; and
`rate(2)` on an imported array was called a function call.

`names.py` now decides what a name is in a routine, in Fortran's order: its own
declarations, its imports (`only`, renames, re-exports, `private`), its host's
names, then external routines. `call`, `recheck`, `follow` and `onward` all use
it. Where the name is not shown to be the claimed routine the answer is
`uncertain`, with the statement and a `bound_to` that cites what decided it:

| reason | when |
|---|---|
| `other_target` | the name is another procedure there, or was in another module when cited |
| `not_a_procedure` | it is an array, another variable, an argument or a type |
| `not_visible` | the routine exists but nothing brings it into scope |
| `unresolved_name` | a generic name, a procedure pointer, a module not in the source, two imports of one name, an `associate` or `block` name, or a preprocessor condition |

`follow` calls a module variable `shared` only if the caller and the routine
reach the same declaration and its components exist. If only the routine sees
it, `through` says `module`. A routine none of whose calls can be confirmed is
not described at all.

| Check | Result |
|---|---|
| Expected targets in the regression tests, compiled with gfortran 12.2.0 | **18 of 18** agree |
| Names the facts say a routine reads, found as a variable there too | release **11,840 of 11,840**; dev **11,955 of 11,955** |
| Component paths read, found in the types | release 21,747 of 21,779; dev 22,265 of 22,297; the rest use a type name declared twice |

The independent review compiled small Fortran controls with GNU Fortran 12.2.0.
Changing a module import changed the result of `pay` from 11 to 29. Changing
`rate(2)` from a function call to an array lookup changed the result from 99
to 9. Both invalidated the original citation. On SWAT+ 62.0.0 and dev
`5ed5c9b`, `pl_nup` passed plant nitrogen to `nuts` as `u1`. The report no
longer claims that `nuts` can also access the module variable directly.

To repeat the focused tests in a fresh checkout, run
`python -m pytest -q -rs tests/test_verification.py` from the repository root.
For the source-backed tests, set `SWATPLUS_REFERENCE_CORPUS` to the parser
checkout at `110c2a24` and `SWATPLUS_SOURCE` to the SWAT+ 62.0.0 checkout
at `de210d64`. Check the skip summary when either input is missing.

Citation format 2 records the module that defines the routine. Regenerate
format 1 citations with `call` before using `recheck`.

## 1. A call claim, and its citation later

| `call` says | when |
|---|---|
| `supported` | the parser and the statement text both show the call on that line |
| `contradicted` | the line holds another statement, none, or is outside the caller; the real calls are listed |
| `uncertain` | stale or missing source, a name defined twice or standing for something else, a call inside `#if`, or parser and text disagreeing |

A supported claim carries a citation: statement, exact lines, fingerprints,
conditions and loops, neighbouring statements, and the caller's other calls.

| `recheck` says | when |
|---|---|
| `unchanged`, `moved` | the same statement is on the same line, or another one |
| `changed` | the statement differs and is the only call left unmatched on either side |
| `missing` | the caller, the callee or this call is gone, with no candidate |
| `uncertain` | the name now stands for something else, a repeated call its surroundings do not single out, a renamed caller or callee, several possible pairings, or a citation that is altered or incomplete |

"Same statement" ignores case, spacing and comments. `exact_lines_same` and
`surroundings` report those separately, so a call under a new condition reads
`unchanged` with `surroundings: changed`.

Measured with `scripts/check_verification.py`, 62.0.0 (`de210d6`) to dev
`5ed5c9b`, parser `110c2a2`:

| | |
|---|---|
| Indexed calls supported at their line | **2,344 of 2,344** |
| Same claim one line after the statement | 2,284 contradicted; 3 supported, which are real neighbouring calls in `output_landscape_init` |
| Citation rechecked against the same tree | 2,344 unchanged |
| Rechecked on dev | 1,196 unchanged, 1,063 moved, 10 changed, 17 missing, 58 uncertain |
| Second look, separate from the matcher | no unchanged or moved line lacked the cited text; no missing one-line statement was still in its caller |

`hru_control` calling `et_pot` moved from line 297 to 306. `cal_parm_select`
calling `chg_par` at line 93 is `uncertain`: several of its calls changed.

The parser takes `write (*,*) "call apply (j, 9.)"` for a call. Neither SWAT+
tree has such a line, but a test does, and the answer there is `uncertain`.

## 2. The PET switch

`switch` follows the variable back to its defining module. If several modules
declare the same path, the report returns `uncertain` and lists the candidates.
Choose one with `swatplus-verify switch bsn_cc%pet --module basin_module --source swatplus`
or `switch_report(index, source, "bsn_cc%pet", module="basin_module")`.

Each use must resolve to that declaration. For example, after
`use basin_module, only: chosen => bsn_cc`, the report includes `chosen%pet`
and records that spelling in `local_path`. A local variable or argument called
`bsn_cc` is excluded. The same check applies to assignments and file reads.
When several routines read the same file, each column position comes from
the specific routine and record that read the switch.

`bsn_cc%pet` on 62.0.0, kept in three separate places in the answer:

| | |
|---|---|
| Default | 0, `basin_module.f90:20`, held before any file is read |
| Documented | 0, 1 and 2, lines 21 to 23 |
| Tested | 3 at `basin_read_cc.f90:30`; 0, 1, 2 and 3 in the `select case` at `et_pot.f90:115` |

So **3 is tested but not in the option list**. `et_pot.f90:273` comments it as
reading PET values in. The select has no `case default`. Dev adds a test,
`/= 1` at `et_act.f90:113`, which is commented out in the release.

The configured value and the branch that ran are listed as gaps. `pointers`
gives DataSelector the column (`codes.bsn`, position 3, data after line 2) and
Investigator the lines to watch.

## 3. One call, one parameter or pool

- **Repeated sites and a rename.** `cal_parm_select` calls `curno` six times
  with `cn2(ielem)`, which arrives as `cnn`. `curno` also sets the shared `cn2`
  itself, so the answer warns that one variable has two names.
- **A parameter.** `frt_kg` reaches `pl_fert` from four callers;
  `hru_control.f90:191` passes `pcom(ihru)%fert_fut(ifrt)%fert_kg`. Inside, 20
  statements compute from it. Nitrogen pools share fertilizer fractions with
  `fertn`, a weak `same_variables` pair.
- **A pool and its budget.** `soil1%mn%no3` in `nut_nminrl`, with `hnb_d`:

| Pool update | Budget update | Shared term |
|---|---|---|
| `:130` + `hmn` | `:134` `act_nit_n` + `hmn` | same conditions |
| `:186` - `wdn`, floored at 0.0001 | `:188` `denit` + `wdn` | pool line has one more condition |
| `:172` + `.8 * decomp%n` | none found in this routine | |

These are **candidates to check, not errors**. The floor at line 186 and the
unpaired line 172 are places where a run could show a difference.

No SWAT+ call passes one of its own routines a keyword argument, so keywords are
covered by a test tree only. The expression reader agrees with the index's own
reads on all 29,940 variables read in assignments, and on all 30,496 on dev.
Dev found a defect the release could not: a `contains` routine
(`cbn_rsd_transfer.f90:111`) uses its host's local names. That is fixed and
tested. A host's local variable is still not followed into such a routine.

## 4. Asking for less

Every section reports `total`, `shown`, `omitted` and, when there is more,
`next_offset`. `--section pairs --limit 5` returns one section and still counts
the rest. Rows keep their exact `source_lines`.

Optional advice for a client, also added to an answer by `--guidance`:

- Ask for one section and a small limit first. Page on only while the omitted
  rows could change the answer, and say how many were left out.
- Two answers with the same `pin` describe the same source, so the evidence can
  be reused. If the pin differs, recheck the citation.
- Keep `source_lines` and the citation with any summary.
- `uncertain` is not a weak yes.

Whether this saves a client tokens was **not measured**.

## Limits

- The SWAT+ checks used source only. The compiled examples were separate
  test programs. No SWAT+ run, configured value or HRU balance was verified.
- `call` reads one structured claim, never prose.
- A citation's fingerprint shows accidental edits. Anyone can make a new one, so
  it does not prove origin. Recheck does not re-prove the original claim.
- A procedure's calls to itself are not in the facts and stay `uncertain`.
- Calls through a pointer or generic name are not resolved. A call under a
  renamed import is not credited to the routine it reaches: `call` answers
  `uncertain`, and `follow` lists the rename as a gap.
- `include`, submodules and `use` inside a `block` leave names unresolved. So does
  a `use` of a module outside the source, for names found nowhere nearer.
  `private` applied to a module's name (Fortran 2018) is not read.
- `switch` targets module variables. An import it cannot resolve leaves a
  `binding` gap. It omits column positions for incomplete records and for
  fields at or beyond a variable-length repeat.
- A pair needs identical term text, or shared variables for a named budget.
  `a*b` and `b*a` do not match. Signs are as written; `set_between` uses line
  order, not loop order.
- `follow` goes one call deep. `onward` names the next calls.
- Only `bsn_cc%pet` was checked in detail. Other switches use the same rules.
- DataSelector and Investigator were not called, so the pointers are untested
  against them.
