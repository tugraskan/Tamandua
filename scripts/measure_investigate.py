#!/usr/bin/env python3
"""Measure investigate_source replies against the existing lookups for the same evidence.

    python scripts/measure_investigate.py [--facts swatplus-facts.json] [--json out.json]

Sizes are the UTF-8 bytes of the tool text a client receives, from the server's
own request handler with ``--compact``. ``one lookup`` is the closest single
existing call. ``with conditions`` adds a ``context_at`` for each site the short
reply shows, which is what it takes to get the same conditions from the
existing tools. ``all pages`` follows every ``next`` in the requested sections
to the end. No model is involved, so this says nothing about how a model behaves.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

from tamandua.index import READ_KINDS, load_snapshot
from tamandua.mcp.server import handle, load_bundled_snapshot

#: The reply counts outputs in a section of their own, so the comparison leaves them out too.
NOT_OUTPUT = ",".join(kind for kind in READ_KINDS if kind != "output")

CASES = (
    ("Where is aqu_d%rchrg set?", [("writers", {"variable": "aqu_d%rchrg"})]),
    ("Where is aqu_d%rchrg set and used?", [("trace_variable", {"variable": "aqu_d%rchrg"})]),
    ("What calls aqu_1d_control?", [("callers", {"procedure": "aqu_1d_control"})]),
    ("What does res_control call?", [("callees", {"procedure": "res_control"})]),
    ("What calls open_output_file?", [("callers", {"procedure": "open_output_file"})]),
    ("Which routine reads aquifer.aqu?", [("file_io", {"file": "aquifer.aqu"})]),
    ("What writes aquifer_day.txt?", [("file_io", {"file": "aquifer_day.txt"})]),
    ("How is time%day used?", [("uses", {"variable": "time%day", "kind": NOT_OUTPUT})]),
)


def call(index, name, arguments):
    reply = handle(index, {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                   True, None, True)
    if "error" in reply:
        raise SystemExit(f"{name} {arguments}: {reply['error']['message']}")
    return [part["text"] for part in reply["result"]["content"]]


def size(texts):
    return sum(len(text.encode()) for text in texts)


def shown_sites(payload):
    return [(group["in"], int(site["at"].rpartition(":")[2])) for result in payload.get("results", ())
            for groups in result["evidence"].values() for group in groups if "sites" in group for site in group["sites"]]


def follow(index, payload):
    """Every continuation of the first reply, checking that pages do not overlap."""
    total = pages = 0
    waiting = [item for result in payload["results"] for item in result.get("next", ())
               if item["tool"] == "investigate_source"]
    while waiting:
        item = waiting.pop()
        texts = call(index, item["tool"], {**item["arguments"], "limit": 20})
        page = json.loads(texts[0])["results"][0]
        section = item["arguments"]["section"]
        assert page["counts"][section]["shown"] > 0
        total, pages = total + size(texts), pages + 1
        waiting += page.get("next", ())
    return total, pages


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--facts", type=Path, help="default: the bundled snapshot")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    index = load_snapshot(args.facts) if args.facts else load_bundled_snapshot()

    def listed(on):
        return sum(len(json.dumps(handle(None, {"id": 1, "method": method}, True, None, on)["result"],
                                  separators=(",", ":"))) for method in ("initialize", "tools/list"))

    rows = []
    for question, lookups in CASES:
        times = []
        for _ in range(5):
            started = time.perf_counter()
            texts = call(index, "investigate_source", {"question": question})
            times.append((time.perf_counter() - started) * 1000)
        payload = json.loads(texts[0])
        sites = list(dict.fromkeys(shown_sites(payload)))
        one = sum(size(call(index, name, arguments)) for name, arguments in lookups)
        contexts = sum(size(call(index, "context_at", {"procedure": name, "line": line})) for name, line in sites)
        # trace_variable already gives each site its conditions.
        traced = lookups[0][0] == "trace_variable"
        rest, pages = follow(index, payload)
        asked = [counts for result in payload["results"] for name, counts in result["counts"].items()
                 if name in result["evidence"]]
        rows.append({
            "question": question, "status": payload["status"], "reply": size(texts),
            "shown": sum(item["shown"] for item in asked), "total": sum(item["total"] for item in asked),
            "one_lookup": one, "with_conditions": one if traced else one + contexts,
            "calls_with_conditions": 1 if traced else 1 + len(sites),
            "all_pages": size(texts) + rest, "pages": 1 + pages, "ms": round(statistics.median(times), 1)})
    prov = index.provenance
    report = {"source_commit": prov.source_commit, "fingerprint": prov.source_fingerprint,
              "session_bytes_default": listed(False), "session_bytes_with_flag": listed(True), "cases": rows}
    print(f"SWAT+ {prov.source_commit} ({prov.source_fingerprint}), format {prov.format_version}")
    print(f"instructions and tool list: {listed(False):,} bytes by default, {listed(True):,} with --investigate\n")
    print("| Question | Reply | Rows shown | One lookup | With conditions (calls) | All pages (calls) | ms |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in rows:
        print(f"| {row['question']} | {row['reply']:,} | {row['shown']} of {row['total']} | {row['one_lookup']:,} "
              f"| {row['with_conditions']:,} ({row['calls_with_conditions']}) "
              f"| {row['all_pages']:,} ({row['pages']}) | {row['ms']} |")
    if args.json:
        args.json.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
