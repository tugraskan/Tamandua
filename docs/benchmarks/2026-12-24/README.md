# Tamandua source lookup benchmark, 24 December 2026

Tamandua saved time and uncached input on both Claude models. Opus was faster in 10 of 12 pairs. Sonnet saved the most uncached input, about a quarter. Both Codex selectors used more time and uncached input overall. Luna skipped Tamandua in seven of 12 assisted sessions. Even the five pairs with a lookup took longer in aggregate.

For this workload I would offer the current tool by default on Claude. For Codex I would first test a narrower lookup for complex questions and measure whether it reduces repeated shell searches. The sample covers only six questions, and Astra's time change reversed between rounds.

## Results for 48 matched pairs

Each pair used the same question and model with plain local search (B) and again with Tamandua also available (T). Negative changes mean less time or fewer input tokens. Time is the sum of individual session durations, including startup and retries. Several sessions ran concurrently.

| Model | Pairs | Time | Uncached input | Faster pairs | Any tool call |
| --- | --- | --- | --- | --- | --- |
| Astra | 12 | +4.4% | +9.0% | 5 | 12 |
| Luna | 12 | +9.8% | +13.4% | 4 | 5 |
| Opus | 12 | -7.0% | -12.9% | 10 | 11 |
| Sonnet | 12 | -3.7% | -24.7% | 6 | 12 |

### Time and cache

| Model | B seconds | T seconds | B uncached | T uncached | B cached share | T cached share |
| --- | --- | --- | --- | --- | --- | --- |
| Astra | 785.84 | 820.3 | 255,730 | 278,864 | 84.8% | 85.4% |
| Luna | 643.83 | 707.16 | 372,997 | 423,095 | 77.1% | 82.0% |
| Opus | 718.53 | 668.3 | 794,593 | 692,039 | 67.1% | 68.6% |
| Sonnet | 639.24 | 615.41 | 545,750 | 410,869 | 79.2% | 80.9% |

Uncached input equals all input less cached reads. Claude cache writes count as uncached input. Cache share can rise while uncached volume also rises. Token accounting varies by provider, so compare within a model. The [pair data](pairs.csv) lists the tasks in table order as T1 through T6. It includes input and output token counts, calls, elapsed seconds and CLI estimates. The first column after the round number records which condition ran first. A split value of 1 marks a pair that straddled the usage reset. A zero in a Codex cost column means the CLI supplied no estimate. Shell counts include the provider’s local file-search tools. Tool byte counts use the provider’s own event format and are comparable only within a model.

| Claude estimate | B | T | Change |
| --- | --- | --- | --- |
| Opus | $8.47 | $7.47 | -11.7% |
| Sonnet | $3.28 | $2.71 | -17.4% |

Claude Code reports estimated API charges. Subscription bills can differ.

### Did models actually query the index?

| Model | No call | Provenance only | At least one lookup | Total MCP calls |
| --- | --- | --- | --- | --- |
| Astra | 0 | 3 | 9 | 55 |
| Luna | 7 | 0 | 5 | 34 |
| Opus | 1 | 0 | 11 | 37 |
| Sonnet | 0 | 0 | 12 | 52 |

The main comparison includes every pair. A model could use ordinary local search in either condition. Three rejected local search patterns by Opus are included in the timings. A provenance call checks the selected version. One batch call can contain many lookups.

Restricting the comparison to pairs where the model made at least one lookup beyond provenance gives the following descriptive results. The model chose which tasks to use it on, so this subset cannot isolate the effect of making a call.

| Model | Pairs | Time | Uncached input | Faster pairs | Any tool call |
| --- | --- | --- | --- | --- | --- |
| Astra | 9 | +3.1% | +2.0% | 4 | 9 |
| Luna | 5 | +13.2% | +12.7% | 2 | 5 |
| Opus | 11 | -7.7% | -13.7% | 10 | 11 |
| Sonnet | 12 | -3.7% | -24.7% | 6 | 12 |

### Variation across rounds

| Model | Round 1 time | Round 1 uncached | Round 2 time | Round 2 uncached |
| --- | --- | --- | --- | --- |
| Astra | -2.0% | +12.5% | +11.7% | +5.8% |
| Luna | +18.7% | +20.7% | +1.6% | +6.2% |
| Opus | -7.8% | -13.0% | -6.2% | -12.8% |
| Sonnet | -4.7% | -25.7% | -2.7% | -23.7% |

Time change by question, combining both rounds. The row order corresponds to T1 through T6 in the paired data.

| Question | Astra | Luna | Opus | Sonnet |
| --- | --- | --- | --- | --- |
| Management schedules | -5.1% | +12.0% | -10.6% | +0.3% |
| Fertilizer call paths | +6.8% | +11.3% | -10.4% | +9.9% |
| PET method | +6.6% | -4.0% | -3.9% | -14.0% |
| HRU denitrification | +15.8% | +29.8% | -9.5% | -12.0% |
| Channel links | +2.1% | +4.4% | -8.2% | +13.9% |
| Daily output interval | -0.7% | +0.9% | +1.0% | -16.1% |

### Sensitivity to the provider reset

Six attempts hit provider usage limits and produced no complete answer. The restart reused successful sessions and reran the missing ones. The two halves of three pairs straddled the reset (Astra T3 round 1 and both Claude models T6 round 2). Here are the results with those three pairs removed.

| Model | Pairs | Time | Uncached input | Faster pairs | Any tool call |
| --- | --- | --- | --- | --- | --- |
| Astra | 11 | +5.0% | +9.4% | 4 | 11 |
| Luna | 12 | +9.8% | +13.4% | 4 | 5 |
| Opus | 11 | -8.6% | -15.8% | 10 | 10 |
| Sonnet | 11 | -3.2% | -26.8% | 5 | 11 |

## What the source checks found

I verified ten source locations per question in the tested checkout. The [reference list](sites.txt) identifies the source file, line and a distinguishing term for each location. Each model could cite a location twice per condition across the two rounds. I checked the answers for references to those locations, reviewed shorthand and ranges that the automatic check missed, and checked selected explanations against the actual statements. Across both conditions, 957 of 960 reference checks found a citation or cited range covering the selected line. The three missing locations were all in plain Luna answers, at `basin_module.f90` lines 77 and 271 and `time_control.f90` line 160. These are coverage checks. An answer can cite the right location and still misread the condition.

- **Management schedules, first round.** Luna with Tamandua available reversed a condition in prose. [The reader](https://github.com/swat-model/swatplus/blob/b47b6fff26e5d73efc16bd194394d89a12b426ca/src/mgt_read_mgtops.f90#L28-L33) allocates an empty schedule if the file is **missing** or the name is `null`. The answer said the file existing could trigger that path. Luna did not query the index on that run.
- **Daily interval, first round.** Luna without Tamandua reported about 39 check sites. The source has 36 active interval-equality checks in 35 files. Three other executable references initialize, increment and reset the counter. The assisted answer gave 36 and also used only ordinary search. See [initialization](https://github.com/swat-model/swatplus/blob/b47b6fff26e5d73efc16bd194394d89a12b426ca/src/basin_print_codes_read.f90#L789-L790) and the [daily counter](https://github.com/swat-model/swatplus/blob/b47b6fff26e5d73efc16bd194394d89a12b426ca/src/time_control.f90#L193-L205).
- **Fertilizer, second round.** Luna with the tool available identified the direct callers but left out [the delivery path](https://github.com/swat-model/swatplus/blob/b47b6fff26e5d73efc16bd194394d89a12b426ca/src/wallo_pou_deliv.f90#L59-L67) into water treatment and use. It did not query Tamandua on this question either.
- **PET, second round.** Luna with Tamandua cited the right lines but named the expression as `w%pet`. [Case 3](https://github.com/swat-model/swatplus/blob/b47b6fff26e5d73efc16bd194394d89a12b426ca/src/et_pot.f90#L273-L276) actually reads `wst(iwst)%weat%pet`.
- **Denitrification.** Both first-round Luna answers omitted at least one soil-layer loop endpoint and where the caller obtains the HRU index. The second assisted answer used 16 calls and supplied both, including [the HRU assignment](https://github.com/swat-model/swatplus/blob/b47b6fff26e5d73efc16bd194394d89a12b426ca/src/command.f90#L280-L282) and the loop spanning lines 290 to 1026 in `cbn_zhang2.f90`. The second plain answer also covered the requested boundaries.

These findings support checking branch conditions and call paths on the source. This was a static review. No simulation or full correctness grade was part of the timing study.

## How the test ran

- [SWAT+ dev b47b6ff](https://github.com/swat-model/swatplus/tree/b47b6fff26e5d73efc16bd194394d89a12b426ca) was clean. Tamandua 0.6.0 feature code at [fe47fe7](https://github.com/tugraskan/Tamandua/commit/fe47fe74c6dedb93ef3415dce42b82d845559078) loaded format 11 with source fingerprint `838f3a74bcbf822b677a1ea754708e76` and parser `110c2a24`. The server checked the package path and file hashes at launch. Index building was outside timed sessions.
- Codex CLI 0.180.0 requested `gpt-6.3-astra` and `gpt-6-luna`. These are selectors, as this CLI did not confirm the serving model. Claude Code 2.1.358 reported `claude-opus-5-6` and `claude-sonnet-5-6`. Both used medium effort, fresh read-only sessions and the selected tree. Codex could use the shell and Claude had Read, Grep and Glob. The tool condition made 20 compact Tamandua tools available. The output reader was disabled.
- Six questions, two rounds and two conditions per model. The order alternates by question and reverses in round two. Eight pilot sessions on daily reservoir output are excluded. Up to three pairs ran concurrently per provider. Provider load, cache history and the gap between attempts can influence durations. The results describe these six questions. They do not measure Investigator caching or SWAT+ runtime behavior.
