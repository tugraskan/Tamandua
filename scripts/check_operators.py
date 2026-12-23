"""Check resolved record operators against the calls gfortran compiles.

    python scripts/check_operators.py /path/to/swatplus/src --work build/operators-gfortran

Compiles every ``.f90`` file into ``--work`` with ``-fdump-tree-original-lineno``
and compares, for each file and statement, the operator functions gfortran calls
with those ``operator_facts`` resolved. The compiler shares no code with the
resolver, so agreement is evidence and a difference is a defect in one of them.

The source tree is only read. Calls written by name count on gfortran's side
too, so a function called both ways would show as a difference. ``main.f90.in``
is a CMake template and is not compiled. Needs gfortran and the parser.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from tamandua.index import build_source_index
from tamandua.index.build import resolve_source
from tamandua.index.reads import logical_statement_spans

FLAGS = ["-cpp", "-O0", "-ffree-line-length-none", "-w", "-fdump-tree-original-lineno"]


def compile_tree(files: list[Path], work: Path, jobs: int) -> dict[str, str]:
    """Compile in module order; returns the files that failed and why."""
    text = {file: file.read_text(encoding="utf-8", errors="replace").lower() for file in files}
    owner = {name: file for file in files
             for name in re.findall(r"^\s*module\s+(?!procedure\b)(\w+)\s*(?:!.*)?$", text[file], re.M)}
    needs = {file: {owner[name] for name in
                    re.findall(r"^\s*use\s*(?:,\s*\w+\s*::)?\s*(\w+)", text[file], re.M) if name in owner} - {file}
             for file in files}

    def run(file: Path) -> tuple[Path, str | None]:
        done = subprocess.run(
            ["gfortran", *FLAGS, "-J", str(work), "-c", str(file), "-o", str(work / f"{file.stem}.o")],
            capture_output=True, text=True, cwd=work)
        return file, None if done.returncode == 0 else done.stderr[:300]

    finished: set[Path] = set()
    failed: dict[str, str] = {}
    left, busy = set(files), set()
    with ThreadPoolExecutor(jobs) as pool:
        while left or busy:
            ready = {file for file in left if needs[file] <= finished}
            left -= ready
            busy |= {pool.submit(run, file) for file in ready}
            if not busy:
                failed.update((file.name, "circular module use") for file in left)
                break
            done, busy = wait(busy, return_when=FIRST_COMPLETED)
            for future in done:
                file, error = future.result()
                finished.add(file)
                if error:
                    failed[file.name] = error
    return failed


def compiled_calls(files: list[Path], work: Path, functions: set[str]) -> Counter:
    """Calls by file, first line of the statement, and function."""
    found: Counter = Counter()
    # The dump puts `[path:line:column]` before each located expression, and the
    # nearest one before a call is the statement it belongs to.
    token = re.compile(r":(\d+):\d+\]|\b(\w+) \(")
    for file in files:
        dumps = sorted(work.glob(f"{file.name}.*.original"))
        if not dumps:
            continue
        starts: dict[int, int] = {}
        for item in logical_statement_spans(file.read_text(encoding="utf-8", errors="replace")):
            starts.update(dict.fromkeys(range(item.line, (item.end_line or item.line) + 1), item.line))
        line = 0
        for text in dumps[-1].read_text(encoding="utf-8", errors="replace").splitlines():
            if not text.startswith(" "):
                continue  # a function's own heading
            for position, name in token.findall(text):
                if position:
                    line = int(position)
                elif name in functions:
                    found[(file.name, starts.get(line, line), name)] += 1
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path)
    parser.add_argument("--work", type=Path, required=True, help="directory for objects and dumps")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--reuse", action="store_true", help="compare with the dumps already in --work")
    args = parser.parse_args()
    source = resolve_source(args.source)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    files = sorted(source.glob("*.f90"))
    failed = {} if args.reuse else compile_tree(files, work, args.jobs)
    index = build_source_index(source)
    facts = index.operators
    names = {file.name for file in files}
    resolved = Counter((Path(index.procedure(use.procedure).location.partition(":")[0]).name, use.line, use.function)
                       for use in facts.uses if use.function)
    skipped = {key: count for key, count in resolved.items() if key[0] not in names}
    resolved.subtract(skipped)
    compiled = compiled_calls(files, work, set(facts.functions))
    different = [(key, resolved[key], compiled[key]) for key in sorted({*resolved, *compiled})
                 if resolved[key] != compiled[key]]
    print(f"files compiled   {len(files) - len(failed)} of {len(files)}" + (" (reused)" if args.reuse else ""))
    print(f"calls resolved   {sum(resolved.values())}; unresolved {sum(not use.function for use in facts.uses)}")
    print(f"calls compiled   {sum(compiled.values())}")
    print(f"not compared     {sum(skipped.values())} in files gfortran was not given")
    print(f"differences      {len(different)}, by file, statement and function")
    for (file, line, name), ours, theirs in different[:20]:
        print(f"  {file}:{line} {name}: resolved {ours}, compiled {theirs}")
    for name, error in list(failed.items())[:5]:
        print(f"  not compiled: {name}: {error}")
    return 1 if different or failed else 0


if __name__ == "__main__":
    sys.exit(main())
