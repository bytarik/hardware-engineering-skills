#!/usr/bin/env python3
"""Run many skill checks in parallel from one JSON file and write one verdict, JSON, and SARIF report (stdlib only).

Usage: run_checks.py design/checks.json [--out design/gates/checks] [--jobs 4]
       run_checks.py <project folder> [--board PATH] [--out design/gates/checks]     everything that can be checked without a config
With a folder it scans the project, exports netlist, ERC, and DRC with kicad-cli, runs every check that needs no hand-written input,
adds design/board-graph.json, ledger.json, intent.json, and change-plan.json + baseline.xml where they exist, and names what was NOT checked.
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
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from drc_audit import find_kicad_cli
from project_scan import HARD_RULES, OLD_PATH, RULE_FLOOR

HERE = Path(__file__).resolve().parent
ALLOWED = {"pcb_audit.py", "drc_audit.py", "intent_check.py", "gerber_audit.py", "netlist_rules.py", "copper_solver.py", "assembly_prep.py", "gate_state.py", "board_graph.py", "project_scan.py", "ledger.py"}
LEVEL = [
    (re.compile(r"^\s*(VIOLATION|UNDER-WASHER|OUT-OF-BOARD|MISMATCH|ERROR:|\[(ERROR|UNCONNECTED|PARITY)\])"), "error"),
    (re.compile(r"^\s*(OPEN/MISSING|MISSING|UNCHECKABLE|\[CRITICAL WARNING\]|REVIEW\b|\[REVIEW\]|DENSE CELL|WARNING)"), "warning"),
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


def strict_copy(pcb: Path, folder: Path) -> Path | None:
    """A copy of the board whose lowered, ignored, and hidden design rules are back on; None when none was touched."""
    try:
        pro = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
        ds = pro["board"]["design_settings"]
        rules, sev = ds.setdefault("rules", {}), ds.setdefault("rule_severities", {})
        low = [k for k, (floor, _) in RULE_FLOOR.items() if rules.get(k) is not None and float(rules[k]) < floor - 1e-9]
        off = [k for k, v in sev.items() if v == "ignore" and k in HARD_RULES]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not low and not off and not ds.get("drc_exclusions"):
        return None
    rules.update({k: RULE_FLOOR[k][0] for k in low})
    sev.update({k: "error" for k in off})
    ds["drc_exclusions"] = []
    folder.mkdir()
    (folder / pcb.name).write_bytes(pcb.read_bytes())
    (folder / pcb.with_suffix(".kicad_pro").name).write_text(json.dumps(pro), encoding="utf-8")
    if (dru := pcb.with_suffix(".kicad_dru")).is_file():
        (folder / dru.name).write_bytes(dru.read_bytes())
    return folder / pcb.name


def auto_config(folder: Path, board: str | None, work: Path) -> dict:
    """The checks a project allows, and under 'not_checked' what stays open."""
    scan_cmd = ["project_scan.py", str(folder), "--out", str(work / "intake.json")] + (["--board", board] if board else [])
    subprocess.run([sys.executable, "-B", str(HERE / scan_cmd[0]), *scan_cmd[1:]], capture_output=True, timeout=120)
    if not (work / "intake.json").is_file():
        raise ValueError("the folder could not be scanned")
    found = [b["board"] for b in json.loads((work / "intake.json").read_text(encoding="utf-8"))["boards"]]
    checks = [{"name": "files", "run": scan_cmd}]
    open_points: list[str] = []
    if not found:  # a new design: the schematic alone can be checked too
        tops = [p.with_suffix(".kicad_sch") for p in sorted(folder.glob("**/*.kicad_pro")) if p.with_suffix(".kicad_sch").is_file() and not OLD_PATH.search(str(p.relative_to(folder)))]
        if len(tops) != 1:
            raise ValueError(f"no board, and {len(tops)} projects with a schematic; name the folder of one")
        open_points.append("layout: there is no board yet")
    elif len(found) != 1:
        raise ValueError(f"{len(found)} boards could be meant ({', '.join(found)}); name one with --board")
    pcb = tops[0].with_suffix(".kicad_pcb") if not found else Path(board).resolve() if board and Path(board).is_file() else folder / found[0]
    sch, net = pcb.with_suffix(".kicad_sch"), work / "netlist.xml"
    cli = find_kicad_cli()
    if cli is None:
        open_points.append("ERC, DRC, and the netlist: kicad-cli is not installed")
    else:
        jobs = [] if not found else [[cli, "pcb", "drc", "--format", "json", "--severity-all", "--schematic-parity", "-o", str(work / "drc.json"), str(pcb)]]
        if sch.is_file():
            jobs += [[cli, "sch", "export", "netlist", "--format", "kicadxml", "-o", str(net), str(sch)], [cli, "sch", "erc", "--format", "json", "--severity-all", "-o", str(work / "erc.json"), str(sch)]]
        if strict := strict_copy(pcb, work / "strict") if found else None:
            jobs.append([cli, "pcb", "drc", "--format", "json", "--severity-all", "-o", str(work / "strict.json"), str(strict)])
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda c: subprocess.run(c, capture_output=True, timeout=300), jobs))
        for kind in ("drc", "erc") if found else ("erc",):
            if (work / f"{kind}.json").is_file():
                checks.append({"name": kind, "run": ["drc_audit.py", kind, str(work / f"{kind}.json"), *(["--project", str(pcb.with_suffix(".kicad_pro"))] if pcb.with_suffix(".kicad_pro").is_file() else [])]})
            else:
                open_points.append(f"{kind.upper()}: kicad-cli wrote no report")
        if strict and not (work / "strict.json").is_file():
            open_points.append("DRC with the switched-off rules on: kicad-cli wrote no report")
        elif strict:
            before = json.loads((work / "drc.json").read_text(encoding="utf-8")) if (work / "drc.json").is_file() else {}
            after = json.loads((work / "strict.json").read_text(encoding="utf-8"))
            key = lambda v: (v.get("type"), tuple(sorted(str(i.get("uuid")) for i in v.get("items") or [])))
            known = {key(v) for v in before.get("violations") or []}
            after["violations"] = [{**v, "severity": "error"} for v in after.get("violations") or [] if key(v) not in known and v.get("type") in HARD_RULES]
            (work / "strict.json").write_text(json.dumps(after), encoding="utf-8")
            checks.append({"name": "drc with the switched-off rules on", "run": ["drc_audit.py", "drc", str(work / "strict.json")]})
    checks += [] if not found else [{"name": "outline", "run": ["pcb_audit.py", "density", str(pcb), "--max-cell-pct", "1e9"]}, {"name": "decoupling", "run": ["pcb_audit.py", "decoupling", str(pcb), *(["--netlist", str(net)] if net.is_file() else [])]}, {"name": "screws", "run": ["pcb_audit.py", "mounting-holes", str(pcb), "--allow-no-holes"]}]
    have = {n: next((p for p in (folder / "design" / n, pcb.parent / "design" / n, pcb.parent / n) if p.is_file()), None) for n in ("board-graph.json", "ledger.json", "intent.json", "change-plan.json", "baseline.xml")}
    if net.is_file():
        checks.append({"name": "wiring", "run": ["netlist_rules.py", str(net)]})
        graph, led = have["board-graph.json"], have["ledger.json"]
        if graph:
            checks.append({"name": "calculation", "run": ["board_graph.py", "check", str(graph), str(net), *(["--board", str(pcb)] if found else [])]})
        if led:
            checks.append({"name": "pins", "run": ["ledger.py", "check", str(led), str(net), *(["--graph", str(graph)] if graph else []), *(["--texts", str(led.parent / "datasheets")] if (led.parent / "datasheets").is_dir() else [])]})
        if have["intent.json"]:
            checks.append({"name": "intent", "run": ["intent_check.py", str(have["intent.json"]), str(net)]})
        if have["baseline.xml"]:
            checks.append({"name": "changes", "run": ["ledger.py", "diff", str(have["baseline.xml"]), str(net), *(["--plan", str(have["change-plan.json"])] if have["change-plan.json"] else [])]})
    else:
        open_points.append("wiring, currents, and pins: there is no netlist")
    open_points += [text for name, text in (("board-graph.json", "voltages, currents, heat, and ratings: no design/board-graph.json (board_graph.py draft)"),
                                            ("ledger.json", "pins against the datasheets: no design/ledger.json (ledger.py draft)")) if not have[name]]
    open_points += ["loop stability, EMC, mechanics, firmware, and the datasheets themselves: no script judges them", "fabrication files: run drc_audit.py gerber-match and bom-cpl-match on the package that is sent"]
    checks = checks if found else checks[1:]  # the scan would only repeat that the board is missing
    return {"board": str(pcb), "checks": checks, "not_checked": open_points}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config", help="checks.json, or a project folder")
    ap.add_argument("--board", help="With a folder: the board to check when it holds several")
    ap.add_argument("--root", default=".", help="Project folder that relative paths refer to")
    ap.add_argument("--out", help="Report path prefix; writes <out>.json and <out>.sarif")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=300.0, help="Seconds per check")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as work:
        try:
            cfg = auto_config(Path(args.config).resolve(), args.board, Path(work)) if Path(args.config).is_dir() else json.loads(Path(args.config).read_text(encoding="utf-8"))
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
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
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
    for text in cfg.get("not_checked") or []:
        print(f"NOT CHECKED {text}")
    states = [r["state"] for r in results]
    rc = 1 if "FAIL" in states else 2 if {"UNCHECKABLE", "ERROR"} & set(states) else 0
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.with_name(out.name + ".json").write_text(json.dumps({"verdict": rc, "results": results, "not_checked": cfg.get("not_checked") or []}, indent=1), encoding="utf-8")
        out.with_name(out.name + ".sarif").write_text(json.dumps(to_sarif(results, str(cfg.get("board", args.config))), indent=1), encoding="utf-8")
    print("CHECKS: " + " | ".join(f"{states.count(s)} {s}" for s in ("PASS", "FAIL", "UNCHECKABLE", "ERROR", "SKIPPED") if s in states or s in ("PASS", "FAIL")))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
