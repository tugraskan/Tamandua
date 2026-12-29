# One short, cited reply per source question (opt-in)

24 December 2026. `investigate_source` is off by default. Start the server with
`--investigate` to offer it. The [paired benchmark](benchmarks/2026-12-24/README.md)
found that some models repeated searches or skipped the tools. This is an attempt
to reduce the calls needed for a first answer. **No model has been tested with it.**

## Turn it on and off

```bash
swatplus-mcp --compact --investigate                       # bundled release
swatplus-mcp --source /path/to/swatplus --compact --investigate
```

In a client config, add `"--investigate"` to `args`. Remove it and restart the
server to switch it off. Without the flag the tool list, instructions and every
reply are the same as before. With it, one tool is added at the top of the list,
the start-up instructions point to it, and the 21 existing tools still behave the
same. The facts format has not changed.

## Interface

Give `question` or `target`, not both.

| Argument | Meaning |
| --- | --- |
| `question` | A question that names the variable, procedure or file. At most 500 characters. |
| `target` | One exact name: `aqu_d%rchrg`, `aqu_1d_control`, `aquifer.aqu` |
| `task` | `variable`, `procedure` or `file`. Needed when a name could be more than one. |
| `within` | Only sites in this procedure. For a procedure target, the caller. For a variable, also the module that declares it. |
| `section`, `offset` | One section, from its `next_offset`. Need `target` and `task`. |
| `limit` | Sites per section, 1 to 20. Default 6. |

Sections:

- **variable**: `declarations`, `writes`, `inputs`, `uses`, `outputs`, `possible_record_writes`, `possible_record_outputs`, `possible_copy_inputs`
- **procedure**: `callers`, `callees`, `files`, `paths`, `arguments`, `loops`
- **file**: `opens`, `reads`, `writes`, `positions` (close, rewind, backspace)

Part of the reply to `{"question": "Which routine reads aquifer.aqu?"}` on 62.0.0:

```json
{"status":"found","results":[{"target":"aquifer.aqu","task":"file",
 "matched_by":"file name in the question",
 "counts":{"reads":{"total":7,"shown":6,"next_offset":6}},
 "evidence":{"reads":[
  {"in":"aqu_read","under":["else @28 (only if false: if (.not. i_exist .or. in_aqu%aqu == \"null\") then @26)","do @29"],
   "sites":[{"at":"aqu_read.f90:31","op":"read","unit":"107","fields":["titldum"]}]},
  {"in":"aqu_read","under":["@28","@29","do while (eof == 0) @35"],
   "sites":[{"at":"aqu_read.f90:36","op":"read","unit":"107","fields":["i"]}]}]},
 "next":[{"tool":"investigate_source","arguments":
  {"target":"aquifer.aqu","task":"file","section":"reads","offset":6}}]}]}
```

- `under` lists the enclosing conditions and loops, outermost first. A bare
  `@28` repeats the header already quoted at line 28 of that routine.
- `counts` covers every section with rows, including ones not shown.
  `none_indexed` means zero. `unavailable` means these facts cannot say.
- `text_in` means the statement is quoted at the same line in that section.
- A site without `text` has no stored statement. Read the source line.
- `next` holds calls to run as they are.

## What it will not guess

`status` is `found`, `partial`, `no_evidence`, `ambiguous`, `not_found` or
`unsupported`. `no_evidence` means the name is known but the requested sections
have no rows. That is not proof that something never happens.

- Names with `_`, a digit, `%`, a file extension or quotes are looked up. So is
  the object of "calls". Other ordinary words that match an indexed name are
  returned as candidates, or listed as not looked up when something else matched.
- A component under several records, a name declared in several modules or
  routines, or a name with two meanings returns candidates to pass back.
- A bare component resolves on its own only when one indexed path ends in it.
  `matched_by` says so.
- With an index older than format 12, variable results are marked `partial`.
  Each page includes a `coverage_note` explaining which assignments can be
  missing. Known sites are still shown. Rebuild the index with `swatplus-build`
  before relying on a claim that no assignment was found.
- A misspelled name returns `similar_spelling` and no evidence.
- When a question names one procedure and a variable or file, the sites are
  limited to that procedure. `rows_outside_within` counts the rest
  across all sections.
- A name the question rules out ("outside et_pot", "other than", "but not in") is
  never used as the limit. Leaving it out is not supported either, so nothing is
  filtered, the name is listed under `unresolved`, and the status is `partial`.
  "Where else" and "other routines" also lift the limit, with a note.
- "Does surface call sq_daycn?" keeps `surface` as the caller although it is an
  ordinary word. Direct calls are in `callers` and chains in `paths`. An indexed
  routine name in a question about calls that is not clearly used as one makes
  the reply `partial`.

## Limits on size and work

A reply is at most 8,000 bytes of JSON, including advisories. It covers at most
three targets, and `not_covered` lists the others it recognised. Statements are
cut at 240 characters and conditions at 120, with the number removed. The six
innermost conditions are kept. On dev `b47b6ff`, 6,576 indexed names sampled
evenly from all variables, procedures and files stayed within the limit, and the
slowest took 32 ms on a busy machine.

## Measured payloads

```bash
python scripts/measure_investigate.py                       # bundled 62.0.0
python scripts/measure_investigate.py --facts dev/swatplus-facts.json
```

Bytes of tool text with `--compact`, on 62.0.0 (`de210d6`). "One lookup" is the
closest existing call. "With conditions" adds `context_at` for each site the
reply shows.

| Question | Reply | Rows shown | One lookup | With conditions (calls) | All pages (calls) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Where is aqu_d%rchrg set? | 1,911 | 5 of 5 | 405 | 2,192 (5) | 1,911 (1) |
| Where is aqu_d%rchrg set and used? | 2,928 | 11 of 11 | 6,543 | 6,543 (1) | 2,928 (1) |
| What calls aqu_1d_control? | 811 | 1 of 1 | 77 | 667 (2) | 811 (1) |
| What does res_control call? | 1,744 | 6 of 14 | 187 | 2,714 (7) | 3,647 (2) |
| What calls open_output_file? | 2,056 | 8 of 625 | 26,128 | 28,674 (9) | 101,603 (32) |
| Which routine reads aquifer.aqu? | 1,380 | 6 of 7 | 525 | 2,945 (7) | 1,997 (2) |
| What writes aquifer_day.txt? | 1,144 | 4 of 4 | 351 | 1,739 (5) | 1,144 (1) |
| How is time%day used? | 2,071 | 7 of 88 | 9,854 | 11,236 (7) | 22,809 (6) |

What this shows:

- It is **larger** than one existing lookup for a simple question. `callers`
  answers "What calls aqu_1d_control?" in 77 bytes.
- It is smaller than `trace_variable`, and usually smaller than a lookup plus
  `context_at` for each site. It takes one call instead of several.
- A high fan-out first reply stays short, but reading every page costs **more**
  than the existing exhaustive call. For a complete list, call `callers`, `uses`
  or `writers` directly.
- The flag adds 1,988 bytes of tool list and instructions to each session.

These are payload sizes. They do not show that a model makes fewer calls, spends
fewer tokens or answers better. That needs a separate paired test.

## Other limits

- Everything is static. Conditions are quoted and never evaluated.
- The question reader is a fixed set of English patterns. A question worded
  another way may get a broader reply, or `unsupported`.
- Sites match by spelling with subscripts removed. Routines that declare the same
  name are kept apart. Import renames and `associate` names are not followed. Use
  `swatplus-verify` when that matters.
- `uses` counts source lines, so its totals can be lower than those of
  `trace_variable`, which counts each kind of use on a line.
- `possible_copy_inputs` has one row for each read and later copy, so one read
  line can appear more than once with a different `copied_at`.
- In a question that is not about calls or paths, an ordinary word that names a
  routine ("Does surface use bsn_cc%pet?") does not limit the sites. A note lists it.
- Exclusions are recognised from fixed phrases. One worded another way can still be
  read as a limit, so check `within` in the reply.
- The facts store `module:line` for a module variable. The reply cites the file
  when other items of that module all come from one file.
- Unit numbers, derived types and single source lines are handed to `unit_users`,
  `describe_type` and `context_at`. It is not available inside `batch`.
