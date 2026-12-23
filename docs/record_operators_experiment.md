# Arithmetic hidden in operators on whole records

2026-12-22. SWAT+ 62.0.0 at `de210d6` (fingerprint `5f9751bd...`), parser
`110c2a2`, index format 9.

SWAT+ adds and averages output by writing arithmetic on whole records:

```fortran
hrc_a(j) = hrc_a(j) / time%yrs_prt        ! hru_carbon_output.f90:89
```

`interface operator (/)` in `carbon_module` makes that a call to
`carbon_residue_gl_div`. No `call` or function name appears, so `callers`
answered none, and a field the function handles wrongly could not be seen from
the statement.

## Reproduce

```bash
# the report, from the bundled facts: no parser, source or server needed
swatplus-operators --module carbon_module --out build/record-operators/carbon.md
python -m tamandua.index.operator_report --function carbon_residue_gl_div   # without installing

# the check against the compiler: needs gfortran, the source and the parser
python scripts/check_operators.py /path/to/swatplus --work build/operators-gfortran
```

`--record hrc_a` and `--procedure hru_carbon_output` narrow it other ways,
`--json` gives the same content as data, and `--facts` reads another build.
`build/` is ignored by git.

## How a use is resolved

The function is chosen as a compiler chooses it: the operands' declared type,
kind and rank must match exactly one overload visible in that procedure,
through `use`, `only`, renames, `private` and host association. Nothing is
converted to make a match, so an integer never selects a real overload.

These stay **unresolved**, each with its reason and any possible overloads:

- no visible overload matches, or more than one does
- an operand's type, kind or rank is unknown, or its name or type comes from
  several modules
- polymorphic (`class`) operands, type-bound operators, names rebound by
  `associate` or `select type`, and optional arguments
- interfaces inside conditional compilation

An unresolved use is never listed as a caller. Intrinsic arithmetic on numbers
and functions called by name are not operator uses.

## Checked against gfortran

| | |
|---|---|
| Operator interfaces, functions | 89, 89 |
| Uses resolved | **1,063 of 1,063** |
| Files compiled by gfortran 12.2 | 648 of 648 |
| Calls gfortran compiled | 1,063 |
| Differences by file, statement and function | **0** |

`main.f90.in` is a template and was not compiled; no use was resolved in it.
The release has no ambiguous use, so refusals are covered by synthetic tests
only.

## What the report says about the release

Each finding is judged at each call. It is **explained** when the index holds a
reason (the caller replaces the field itself before anything reads it, the
record is never output, the field only ever holds zero, the function is never called),
**needs review** when the record is output and nothing assigns the field, and
**unknown** otherwise. Across the release: 22, 15 and 13, counted by function
and field under the most serious verdict of any call.

A later assignment explains a finding only when it provably replaces the
operator's value: a whole field of the same element, in the same branch and
loop pass, with no read, output, call or branch in between. `x%flux = x%flux +
y` reads the value it seems to repair, `budget(2)%flux` does not repair
`budget(1)%flux`, and a reset after the output comes too late. Where a later
assignment exists but this cannot be shown, the verdict is unknown and names
what stands in the way. One release case moved from explained to unknown under
this rule: `sw_final` in `hruout_waterbal_mult`, which `lsu_output.f90:42,53` and
`basin_output.f90:35,52` add to rather than replace.

The carbon pilot covers 13 functions and 42 uses. In `carbon_residue_gl_div`
(`carbon_module.f90:502-512`), called at `hru_carbon_output.f90:89` and
`lsu_carbon_output.f90:134`, both before the record is written:

| Field | Source | |
|---|---|---|
| `plant_root_c` | no assignment | the result keeps its default, 0. |
| `plant_surf_c` | assigned at `:506` and `:507`, identically | harmless itself; `plant_root_c` may have been meant |
| `emit_c` | `:511` `hru1%emit_c * const` | multiplied, in a divide |

Also worth reading:

- `org_flux_add1` (`organic_mineral_mass_module.f90:461-462`) sets `mnrstrs1`
  twice, the second time from `mnrstrs2`, and never sets `mnrstrs2`.
- `hruout_waterbal_div` leaves out `sw_init`, `sw_final`, `sno_init` and
  `sno_final`. `hru_output`, `lsu_output` and `basin_output` assign them
  separately, which is explained; nothing indexed does in `hru_lte_output` or
  `lsreg_output`.
- `hruout_pathbal_add`, `_div` and `_ave` leave out several pathogen fields, and
  `hruout_plantweather_add` leaves out `pplnt`.

Record histories list accumulation, averaging, output, reset and deallocation
with the guards around each. A reset counts only when the copied record has zero
defaults and nothing assigns it. A record that is deallocated instead
(`lsreg_output.f90:252-255`) is explained, not reported as never reset.

## Limits

- **Static evidence only.** Nothing was run, so no finding confirms a wrong
  number. A review case may be intended or never reached.
- Guards are shown as written and never evaluated. Units, and whether a divisor
  is the right period, are not compared.
- A `return` or `goto` standing alone between the operator and a later
  assignment in the same branch is not in the facts, so it is not seen.
- Handling is looked for in the calling procedure only. Pointers, aliases and
  routines the record is passed to are not followed.
- `//`, `**` and named operators have no expected arithmetic, so only missing
  and repeated assignments are judged. SWAT+ uses `//` this way.
- The verdicts need `swatplus-rhs.json` beside the facts. Without it uses still
  resolve, and more verdicts are unknown.
- The parser drops the `*8` of `real*8 :: x` and all of `real(8) :: x`, so the
  resolver reads those declarations from the source itself.

## Cost

The base facts grow from 10.11 MB to 10.67 MB (+5.6%). The sidecar changes only
its format number. Extraction adds about 3 s to a build.
