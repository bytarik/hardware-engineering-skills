#!/usr/bin/env python3
"""Run many skill checks in parallel from one JSON file and write one verdict, JSON, and SARIF report (stdlib only).

Usage: run_checks.py design/checks.json [--out design/gates/checks] [--jobs 4]
checks.json (paths are relative to --root, default: current directory):
{"board": "board.kicad_pcb",
 "checks": [{"name": "holes", "run": ["pcb_audit.py", "mounting-holes", "board.kicad_pcb"]},
            {"name": "intent", "run": ["intent_check.py", "design/intent.json", "netlist.xml"]}]}
Only scripts that ship with this skill can be run. "allow_uncheckable": true downgrades rc 2 of one check to a note;
crashes, timeouts, and wrong arguments are ERROR and can never be allowed.
Exit codes: 0 all clean | 1 at least one violation | 2 at least one check could not run (never reported as a pass).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ALLOWED = {"pcb_audit.py", "drc_audit.py", "intent_check.py", "gerber_audit.py", "netlist_rules.py", "copper_solver.py", "assembly_prep.py", "gate_state.py", "block_check.py", "board_graph.py"}
LEVEL = [
    (re.compile(r"^\s*(VIOLATION|UNDER-WASHER|OUT-OF-BOARD|MISMATCH|ERROR:|\[(ERROR|UNCONNECTED|PARITY)\])"), "error"),
    (re.compile(r"^\s*(OPEN/MISSING|MISSING|UNCHECKABLE|\[CRITICAL WARNING\]|REVIEW|DENSE CELL|WARNING)"), "warning"),
]


def run_one(item: dict, root: Path, timeout: float) -> dict:
    name, cmd = str(item["name"]), [str(x) for x in item["run"]]
    t = time.monotonic()
    try:
        r = subprocess.run([sys.executable, "-B", str(HERE / cmd[0]), *cmd[1:]], cwd=root, capture_output=True, timeout=timeout)
        rc, text = r.returncode, (r.stdout + b"\n" + r.stderr).decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        rc, text = 3, f"ERROR: timed out after {timeout:g} s"
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if rc not in (0, 1, 2) or "Traceback (most recent call last)" in text:
        rc = 3
        lines.append("ERROR: the check did not finish normally")
    if rc == 2 and re.search(r"^usage: .*$", text, re.M) and ": error: " in text:
        rc = 3
        lines.append("ERROR: wrong arguments in checks.json")
    state = {0: "PASS", 1: "FAIL", 2: "UNCHECKABLE", 3: "ERROR"}[rc]
    if rc == 2 and item.get("allow_uncheckable") is True:
        state = "SKIPPED"
    found = [{"level": lv, "text": ln.strip()} for ln in lines for rx, lv in LEVEL if rx.match(ln)]
    if state == "FAIL" and not any(f["level"] == "error" for f in found):
        found.append({"level": "error", "text": lines[-1] if lines else "check failed without output"})
    return {"name": name, "command": cmd, "state": state, "seconds": round(time.monotonic() - t, 2), "findings": found, "output": lines}


def to_sarif(results: list[dict], board: str) -> dict:
    items = [
        {"ruleId": r["name"], "level": f["level"], "message": {"text": f["text"]},
         "locations": [{"physicalLocation": {"artifactLocation": {"uri": board}, "region": {"startLine": 1}}}]}
        for r in results for f in r["findings"]
    ]
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0",
        "runs": [{"tool": {"driver": {"name": "pcb-design-checks", "rules": [{"id": r["name"]} for r in results]}}, "results": items}],
    }


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config")
    ap.add_argument("--root", default=".", help="Project folder that relative paths refer to")
    ap.add_argument("--out", help="Report path prefix; writes <out>.json and <out>.sarif")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=300.0, help="Seconds per check")
    args = ap.parse_args()
    try:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        checks = cfg["checks"]
        if not isinstance(checks, list) or not checks:
            raise ValueError("'checks' is empty")
        names = [c["name"] for c in checks]
        if len(set(names)) != len(names):
            raise ValueError("check names must be unique")
        for c in checks:
            if not isinstance(c["run"], list) or not c["run"] or c["run"][0] not in ALLOWED:
                raise ValueError(f"{c['name']}: 'run' must start with one of {', '.join(sorted(ALLOWED))}")
        root = Path(args.root).resolve()
        if not root.is_dir():
            raise ValueError(f"--root is not a folder: {root}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"UNCHECKABLE: bad config: {exc!r}")
        return 2
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:  # each check is its own process, so threads are enough
        results = list(pool.map(lambda c: run_one(c, root, args.timeout), checks))
    for r in results:
        print(f"{r['state']:<11} {r['name']} ({r['seconds']:.1f} s)")
        for f in [f for f in r["findings"]][:5]:
            print(f"    {f['text'][:200]}")
        if len(r["findings"]) > 5:
            print(f"    ... {len(r['findings']) - 5} more in the report")
    states = [r["state"] for r in results]
    rc = 1 if "FAIL" in states else 2 if {"UNCHECKABLE", "ERROR"} & set(states) else 0
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.with_name(out.name + ".json").write_text(json.dumps({"verdict": rc, "results": results}, indent=1), encoding="utf-8")
        out.with_name(out.name + ".sarif").write_text(json.dumps(to_sarif(results, str(cfg.get("board", args.config))), indent=1), encoding="utf-8")
    print("CHECKS: " + " | ".join(f"{states.count(s)} {s}" for s in ("PASS", "FAIL", "UNCHECKABLE", "ERROR", "SKIPPED") if s in states or s in ("PASS", "FAIL")))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
