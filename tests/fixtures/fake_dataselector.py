"""A stand-in for DataSelector's MCP server, speaking the real protocol.

Answers ``check_inputs`` for a dataset of one-record-per-line files, counting
values against the layouts file it is handed, in the shape of
``dataselector-input-preflight/2``. A file ``MODE`` in the dataset makes it
misbehave in one named way.
"""
import hashlib
import json
import sys
import time
from pathlib import Path


def identity(path):
    data = path.read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def check(arguments):
    dataset, layouts = Path(arguments["dataset"]), Path(arguments["layouts"])
    mode = (dataset / "MODE").read_text().strip() if (dataset / "MODE").is_file() else ""
    if mode == "hang":
        time.sleep(60)
    expected = json.loads(layouts.read_text(encoding="utf-8"))
    files, findings = [], []
    for name in (dataset / "file.cio").read_text().split():
        row = {"label": "x", "cio_line": 2, "file": name, "outcome": "unchecked", "reason": "missing", "identity": None,
               "read_at": None, "needed": None, "rows_checked": 0, "rows_unjudged": 0, "short_rows": 0, "bad_value_rows": 0}
        files.append(row)
        if not (dataset / name).is_file():
            continue
        row["identity"] = identity(dataset / name)
        layout = expected["files"].get(name)
        main = next((r for r in layout["records"] if r["role"] == "main"), None) if layout else None
        if main is None:
            row["reason"] = "no_layout"
            continue
        needed = len(main["columns"])
        row.update(outcome="match", reason=None, read_at=main["at"], needed=needed)
        lines = (dataset / name).read_text().splitlines()
        for number, line in enumerate(lines[layout["data_starts_after"]:], start=layout["data_starts_after"] + 1):
            row["rows_checked"] += 1
            if len(line.split()) < needed:
                row["short_rows"] += 1
                row["outcome"] = "short"
                findings.append({"file": name, "line": number, "at_end": number == len(lines), "found": len(line.split()),
                                 "needed": needed, "missing_columns": [], "read_at": main["at"], "message": "short"})
    if mode == "edits":
        with (dataset / files[0]["file"]).open("a") as stream:
            stream.write("more\n")
    commit = expected["provenance"]["source_commit"]
    return {
        "check_version": "dataselector-input-preflight/" + ("1" if mode == "old" else "2"),
        "status": "fail" if findings else "pass", "summary": "\u2014 checked", "error": None, "detail": "full",
        "dataset": {"dir": str(dataset), "file_cio": identity(dataset / "file.cio")},
        "expectations": {"origin": "layouts", "swatplus": {"commit": "other" if mode == "wrong" else commit},
                         "path": str(layouts), "sha256": identity(layouts)["sha256"]},
        "checks": [], "files": files, "findings": findings, "issues": []}


for text in sys.stdin.buffer:
    message = json.loads(text)
    method, result = message["method"], {}
    if method == "tools/list":
        result = {"tools": [{"name": "check_inputs", "inputSchema": {
            "properties": {"dataset": {}, "layouts": {}, "source": {}, "detail": {}}}}]}
    elif method == "tools/call":
        found = check(message["params"]["arguments"])
        result = {"content": [{"type": "text", "text": found["summary"]}], "structuredContent": found}
    if "id" in message:
        answer = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}, ensure_ascii=False)
        sys.stdout.buffer.write(answer.encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()
