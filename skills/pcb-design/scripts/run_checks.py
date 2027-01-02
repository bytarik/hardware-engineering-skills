#!/usr/bin/env python3
"""Run many skill checks in parallel from one JSON file and write one verdict, JSON, and SARIF report (stdlib only).

Usage: run_checks.py design/checks.json [--out design/gates/checks] [--jobs 4]
       run_checks.py <project folder> [--board PATH] [--out design/gates/checks]     everything that can be checked without a config
A folder with several boards gets the whole round for each of them, and connectors that carry the same nets on two boards are compared pin by pin.
For a board in the making the first lines say how far it is and what comes next. With a folder it scans the project, exports netlist, ERC, and DRC with kicad-cli, runs every check that needs no hand-written input,
adds design/board-graph.json, ledger.json, intent.json, and change-plan.json + baseline.xml where they exist, and names what was NOT checked.
What could have been checked and was not (no kicad-cli, no board graph, no ledger) makes exit code 2.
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

from drc_audit import find_kicad_cli, written_by_newer
from netlist_rules import Netlist, Uncheckable, short
from project_scan import CLASS_FLOOR, ERROR_RULES, HARD_RULES, RULE_FLOOR

HERE = Path(__file__).resolve().parent
KICAD_SECONDS = 180
COMMON_NET = re.compile(r"[ADP]?GND|\+?\d+V\d*|VCC|VDD|VBUS|VIN|SDA\d?|SCL\d?|SWDIO|SWCLK|SWO|TMS|TCK|TDI|TDO|N?RST|N?RESET|TXD?|RXD?|unconnected.*", re.I)  # every programming or sensor plug has these
MAX_BOARDS = 6  # more than this is a library or a collection, not one product
ALLOWED = {"pcb_audit.py", "drc_audit.py", "intent_check.py", "gerber_audit.py", "netlist_rules.py", "copper_solver.py", "assembly_prep.py", "gate_state.py", "board_graph.py", "project_scan.py", "ledger.py"}
LEVEL = [
    (re.compile(r"^\s*(VIOLATION|UNDER-WASHER|OUT-OF-BOARD|MISMATCH|ERROR:|\[(ERROR|UNCONNECTED|PARITY)\])"), "error"),
    (re.compile(r"^\s*(OPEN/MISSING|MISSING|UNCHECKABLE|\[CRITICAL WARNING\]|REVIEW\b|TOUCHED|\[REVIEW\]|DENSE CELL|WARNING)"), "warning"),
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


def kicad_job(cmd: list[str], start=subprocess.run) -> tuple[str, str]:
    """(name of the report, what kicad-cli complained about)"""
    name = Path(cmd[cmd.index("-o") + 1]).stem
    try:
        r = start(cmd, capture_output=True, timeout=KICAD_SECONDS)
    except subprocess.TimeoutExpired:  # seen with an old board file; the other checks must go on
        return name, f"no answer within {KICAD_SECONDS} s; open the file in KiCad, save it, and try again"
    words = b" ".join(x for x in (getattr(r, "stdout", b""), getattr(r, "stderr", b"")) if x).decode("utf-8", errors="replace").split()
    return name, " ".join(words)[-160:] if r.returncode else ""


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


def strict_project(pro_file: Path) -> tuple[dict, bool, bool] | None:
    """The project settings with every lowered, silenced, and hidden rule back on, and whether that changes DRC and ERC."""
    try:
        pro = json.loads(pro_file.read_text(encoding="utf-8"))
        ds = pro.setdefault("board", {}).setdefault("design_settings", {})
        erc = pro.setdefault("erc", {})
        rules = ds.setdefault("rules", {})
        low = [k for k, (floor, _) in RULE_FLOOR.items() if rules.get(k) is not None and float(rules[k]) < floor - 1e-9]
        thin = [c for c in (pro.get("net_settings") or {}).get("classes") or [] if c.get("clearance") is not None and float(c["clearance"]) < CLASS_FLOOR - 1e-9]
        changed = []
        for part, hidden in ((ds, "drc_exclusions"), (erc, "erc_exclusions")):
            sev = part.setdefault("rule_severities", {})
            off = [k for k, v in sev.items() if (v == "ignore" and k in HARD_RULES) or (v == "warning" and k in ERROR_RULES | {"pin_to_pin"})]
            sev.update({k: "error" for k in off})
            changed.append(bool(off or part.get(hidden)))
            part[hidden] = []
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    rules.update({k: RULE_FLOOR[k][0] for k in low})
    for c in thin:
        c["clearance"] = CLASS_FLOOR
    return pro, bool(changed[0] or low or thin), changed[1]


def strict_copy(pcb: Path, folder: Path, sheets: list[Path] = (), root: Path | None = None) -> tuple[Path | None, Path | None]:
    """Copies of board and schematic with the strict settings, each None when its rules were not touched."""
    got = strict_project(pcb.with_suffix(".kicad_pro"))
    if got is None or not (got[1] or got[2]):
        return None, None
    pro, drc, erc = got
    root = root or pcb.parent
    home = folder / pcb.parent.relative_to(root)
    home.mkdir(parents=True)
    (home / pcb.with_suffix(".kicad_pro").name).write_text(json.dumps(pro), encoding="utf-8")
    beside = [pcb] if drc and pcb.is_file() else []
    beside += [p for p in (pcb.with_suffix(".kicad_dru"), pcb.parent / "sym-lib-table", pcb.parent / "fp-lib-table") if p.is_file()]
    for f in beside + [s for s in sheets if erc and s.is_file()]:
        if f.is_relative_to(root):
            (folder / f.relative_to(root)).parent.mkdir(parents=True, exist_ok=True)
            (folder / f.relative_to(root)).write_bytes(f.read_bytes())
    board, top = home / pcb.name, home / pcb.with_suffix(".kicad_sch").name
    return (board if board.is_file() else None), (top if erc and top.is_file() else None)


def only_new(strict: Path, before: Path) -> None:
    """Keep what the strict run found beyond the errors of the normal one, as errors."""
    def rows(data: dict) -> list[dict]:
        return [*(data.get("violations") or []), *(data.get("unconnected_items") or []), *(v for s in data.get("sheets") or [] for v in s.get("violations") or [])]

    key = lambda v: (v.get("type"), tuple(sorted(str(i.get("uuid") or i.get("description")) for i in v.get("items") or [])))
    known = {key(v) for v in rows(json.loads(before.read_text(encoding="utf-8"))) if v.get("severity") == "error"} if before.is_file() else set()
    data = json.loads(strict.read_text(encoding="utf-8"))
    pick = lambda found: [{**v, "severity": "error"} for v in found or [] if key(v) not in known and v.get("type") in HARD_RULES]
    data["violations"] = pick(data.get("violations"))
    if "unconnected_items" in data:
        data["unconnected_items"] = pick(data["unconnected_items"])
    for sheet in data.get("sheets") or []:
        sheet["violations"] = pick(sheet.get("violations"))
    if "sheets" in data:
        data.pop("violations")
    strict.write_text(json.dumps(data), encoding="utf-8")


def condense(findings: list[dict]) -> list[str]:
    """One line per kind of finding, so that 200 open connections do not bury one short circuit."""
    kinds: dict[str, list[str]] = {}
    for f in findings:
        text = f["text"]
        rule = re.match(r"\W*[A-Z][A-Z /-]*\]?\s*\[?([a-z][\w-]*)(?=[\]:( ])", text)
        kinds.setdefault(rule[0] if rule else text.split()[0] + re.sub(r"[\d.]+|\(.*?\)|[A-Z]+\d+", "", text.split(":", 1)[-1])[:30], []).append(text)
    return [texts[0][:200] + (f"  (and {len(texts) - 1} more of this kind)" if len(texts) > 1 else "") for texts in kinds.values()]


def find_mates(nets: dict[str, Path]) -> list[tuple[str, str, str, str, int, int]]:
    """Connector pairs of two boards whose pins carry mostly the same net names: (board, ref, board, ref, same, pins)."""
    plugs: dict[str, dict[str, dict[str, str]]] = {}
    parts: dict[str, set[tuple[str, str, str]]] = {}
    for name, xml in nets.items():
        try:
            d = Netlist(str(xml))
        except (Uncheckable, OSError, ValueError):
            continue
        parts[name] = {(r, v, d.footprint[r]) for r, v in d.value.items() if "@" not in r}
        plugs[name] = {r: {p: short(n) for p, (n, _, _) in d.pins[r].items()} for r in d.value if d.is_a(r, "(J|P|CN|X)") and len(d.pins.get(r, ())) >= 4}
    out, names = [], list(plugs)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if len(parts[a] & parts[b]) > 0.5 * min(len(parts[a]), len(parts[b])):
                continue  # two versions of one board: equal plugs, but not for each other
            pairs = [(sum(x[p] == y[p] and not x[p].startswith("unconnected") for p in x if p in y), r, s, max(len(x), len(y))) for r, x in plugs[a].items() for s, y in plugs[b].items()
                     if len({x[p] for p in x if x[p] == y.get(p) and not COMMON_NET.fullmatch(x[p])}) >= 2]
            used: set[str] = set()
            for same, r, s, n in sorted(pairs, key=lambda t: (-t[0], t[1], t[2])):
                if same >= 0.6 * n and r not in used and f"/{s}" not in used:
                    used |= {r, f"/{s}"}
                    out.append((a, r, b, s, same, n))
    return out


def all_configs(folder: Path, board: str | None, work: Path) -> dict:
    """auto_config for the one board, or for each of several, with the connectors between them."""
    if not board:
        subprocess.run([sys.executable, "-B", str(HERE / "project_scan.py"), str(folder), "--out", str(work / "all.json")], capture_output=True, timeout=120)
        found = [b["board"] for b in json.loads((work / "all.json").read_text(encoding="utf-8"))["boards"]] if (work / "all.json").is_file() else []
    if board or not 1 < len(found) <= MAX_BOARDS:
        return auto_config(folder, board, work)
    stems = [Path(f).stem for f in found]
    names = {f: s if stems.count(s) == 1 else Path(f).with_suffix("").as_posix() for f, s in zip(found, stems)}
    cfg: dict = {"board": str(folder), "checks": [], "undone": [], "not_checked": [], "stage": []}
    nets, wiring = {}, {}
    for k, f in enumerate(found):
        (work / str(k)).mkdir()
        one = auto_config(folder, f, work / str(k))
        for c in one["checks"]:
            if c["name"] == "wiring":
                nets[names[f]], wiring[names[f]] = Path(c["run"][1]), c["run"]
            cfg["checks"].append({**c, "name": f"{names[f]}: {c['name']}"})
        cfg["undone"] += [f"{names[f]}: {t}" for t in one["undone"]]
        cfg["stage"] += [f"{names[f]}: {t}" for t in one["stage"]]
        cfg["not_checked"] += [t for t in one["not_checked"] if t not in cfg["not_checked"]]
    for a, r, b, s, same, n in find_mates(nets):
        cfg["stage"].append(f"MATES {a} {r} = {b} {s}: {same} of {n} pins carry the same net; position and side: pcb_audit.py board-mate")
        wiring[a] += ["--mate", str(nets[b]), f"{r}:{s}"]
        wiring[b] += ["--mate", str(nets[a]), f"{s}:{r}"]
    return cfg


def auto_config(folder: Path, board: str | None, work: Path) -> dict:
    """The checks a project allows, and under 'not_checked' what stays open."""
    scan_cmd = ["project_scan.py", str(folder), "--out", str(work / "intake.json")] + (["--board", board] if board else [])
    subprocess.run([sys.executable, "-B", str(HERE / scan_cmd[0]), *scan_cmd[1:]], capture_output=True, timeout=120)
    if not (work / "intake.json").is_file():
        raise ValueError("the folder could not be scanned")
    intake = json.loads((work / "intake.json").read_text(encoding="utf-8"))
    found, plans = [b["board"] for b in intake["boards"]], [b["schematic"] for b in intake.get("schematics") or []]
    checks = [{"name": "files", "run": scan_cmd}]
    open_points: list[str] = []  # nobody can check these with a script
    undone: list[str] = []       # these could be checked and were not: the result is incomplete
    if not found and plans:  # a new design: the schematic alone can be checked too
        open_points.append("layout: there is no board yet")
    elif len(found) != 1:
        raise ValueError(f"{len(found)} boards could be meant ({', '.join(found) or 'none'}); name one with --board")
    pcb = (folder / plans[0]).with_suffix(".kicad_pcb") if not found else Path(board).resolve() if board and Path(board).is_file() else folder / found[0]
    sch, net = pcb.with_suffix(".kicad_sch"), work / "netlist.xml"
    script = lambda *a: subprocess.run([sys.executable, "-B", str(HERE / a[0]), *a[1:]], capture_output=True, timeout=120)
    cli = find_kicad_cli()
    if cli is None:
        undone.append("ERC, DRC, and the netlist: kicad-cli is not installed")
    else:
        jobs = [] if not found else [[cli, "pcb", "drc", "--format", "json", "--severity-all", "--schematic-parity", "-o", str(work / "drc.json"), str(pcb)]]
        if sch.is_file():
            jobs += [[cli, "sch", "export", "netlist", "--format", "kicadxml", "-o", str(net), str(sch)], [cli, "sch", "erc", "--format", "json", "--severity-all", "-o", str(work / "erc.json"), str(sch)]]
        sheets = [folder / i["file"] for b in intake["boards"] + (intake.get("schematics") or []) for i in b.get("sheets") or []]
        strict_pcb, strict_sch = strict_copy(pcb, work / "strict", sheets, folder if pcb.is_relative_to(folder) else None)
        if strict_pcb:
            jobs.append([cli, "pcb", "drc", "--format", "json", "--severity-all", "-o", str(work / "strict-drc.json"), str(strict_pcb)])
        if strict_sch:
            jobs.append([cli, "sch", "erc", "--format", "json", "--severity-all", "-o", str(work / "strict-erc.json"), str(strict_sch)])
        with ThreadPoolExecutor(4) as pool:
            said = dict(pool.map(lambda c: kicad_job(c, subprocess.run), jobs))
        if net.is_file() and "<comp " not in net.read_text(encoding="utf-8", errors="replace"):
            net.unlink()  # the schematic shows no part: its sheets are missing
        made = {"drc": pcb, "erc": sch}
        why = {}
        if any(not (work / f"{k}.json").is_file() for k in made):
            have = subprocess.run([cli, "version"], capture_output=True, timeout=60).stdout.decode("utf-8", errors="replace").strip()
            why = {k: f"the file was written by KiCad {v}, this kicad-cli is {have}: run it with KiCad {v}" for k, f in made.items() if (v := written_by_newer(f, have))}
        project = ["--project", str(pcb.with_suffix(".kicad_pro"))] if pcb.with_suffix(".kicad_pro").is_file() else []
        same = []
        if found and net.is_file():
            same = ["--same-nets"] if script("pcb_audit.py", "parity", str(pcb), str(net)).returncode == 0 else []
            checks.append({"name": "connections", "run": ["pcb_audit.py", "parity", str(pcb), str(net)]})
        for kind in ("drc", "erc") if found else ("erc",):
            if (work / f"{kind}.json").is_file():
                checks.append({"name": kind, "run": ["drc_audit.py", kind, str(work / f"{kind}.json"), *project, *(same if kind == "drc" else [])]})
            else:
                undone.append(f"{kind.upper()}: " + ("there is no schematic with the name of this board" if kind == "erc" and not sch.is_file() else f"kicad-cli wrote no report, {why.get(kind) or 'it said: ' + (said.get(kind) or 'nothing')}"))
        for kind, copy in (("drc", strict_pcb), ("erc", strict_sch)):
            if copy and (work / f"strict-{kind}.json").is_file():
                only_new(work / f"strict-{kind}.json", work / f"{kind}.json")
                checks.append({"name": f"{kind} with the switched-off rules on", "run": ["drc_audit.py", kind, str(work / f"strict-{kind}.json")]})
            elif copy and (work / f"{kind}.json").is_file():
                undone.append(f"{kind.upper()} with the switched-off rules on: kicad-cli wrote no report")
    if found and not net.is_file():
        script("pcb_audit.py", "netlist", str(pcb), "--out", str(net))
        if net.is_file():
            undone.append("netlist: made from the board file, because kicad-cli gave none; what the schematic says beyond the board is not checked")
    stage: list[str] = []
    if found:
        said = script("pcb_audit.py", "progress", str(pcb), *(["--netlist", str(net)] if net.is_file() else []))
        stage = [ln.rstrip() for ln in said.stdout.decode("utf-8", errors="replace").splitlines()] if said.returncode == 2 else []
        if stage:
            undone.append(f"layout: {stage[0].removeprefix('STAGE ')}")
    checks += [] if not found else [{"name": "outline", "run": ["pcb_audit.py", "density", str(pcb), "--max-cell-pct", "1e9"]}, {"name": "decoupling", "run": ["pcb_audit.py", "decoupling", str(pcb), *(["--netlist", str(net)] if net.is_file() else [])]}, {"name": "screws", "run": ["pcb_audit.py", "mounting-holes", str(pcb), "--allow-no-holes"]}]
    have = {n: next((p for p in (folder / "design" / n, pcb.parent / "design" / n, pcb.parent / n) if p.is_file()), None) for n in ("board-graph.json", "ledger.json", "intent.json", "change-plan.json", "baseline.xml", "baseline.kicad_pcb")}
    if have["baseline.kicad_pcb"] and found:
        checks.append({"name": "copper changes", "run": ["pcb_audit.py", "layout-diff", str(have["baseline.kicad_pcb"]), str(pcb), "--plan", str(have["change-plan.json"] or have["baseline.kicad_pcb"].with_name("change-plan.json"))]})
    if net.is_file():
        checks.append({"name": "wiring", "run": ["netlist_rules.py", str(net)]})
        graph, led = have["board-graph.json"], have["ledger.json"]
        if graph:
            checks.append({"name": "calculation", "run": ["board_graph.py", "check", str(graph), str(net), *(["--board", str(pcb)] if found else [])]})
        if led:
            checks.append({"name": "pins", "run": ["ledger.py", "check", str(led), str(net), *(["--graph", str(graph)] if graph else []), *(["--texts", str(texts)] if (texts := next((p for p in (led.parent / "datasheets", folder / "datasheets", folder / "docs" / "datasheets") if p.is_dir()), None)) else [])]})
        if have["intent.json"]:
            checks.append({"name": "intent", "run": ["intent_check.py", str(have["intent.json"]), str(net)]})
        if have["baseline.xml"]:
            checks.append({"name": "changes", "run": ["ledger.py", "diff", str(have["baseline.xml"]), str(net), *(["--plan", str(have["change-plan.json"])] if have["change-plan.json"] else [])]})
    else:
        undone.append("wiring, currents, and pins: there is no netlist")
    undone += [text for name, text in (("board-graph.json", "voltages, currents, heat, and ratings: no design/board-graph.json (board_graph.py draft)"),
                                            ("ledger.json", "pins against the datasheets: no design/ledger.json (ledger.py draft)")) if not have[name]]
    open_points += ["loop stability, EMC, mechanics, firmware, and the datasheets themselves: no script judges them", "fabrication files: run drc_audit.py gerber-match and bom-cpl-match on the package that is sent"]
    return {"board": str(pcb), "checks": checks, "not_checked": open_points, "undone": undone, "stage": stage}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config", help="checks.json, a project folder, or a .kicad_pcb")
    ap.add_argument("--board", help="With a folder: the board to check when it holds several")
    ap.add_argument("--root", default=".", help="Project folder that relative paths refer to")
    ap.add_argument("--out", help="Report path prefix; writes <out>.json and <out>.sarif")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=300.0, help="Seconds per check")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as work:
        try:
            if Path(args.config).suffix == ".kicad_pcb" and Path(args.config).is_file():  # a board file stands for its folder
                args.board, args.config = str(Path(args.config).resolve()), str(Path(args.config).resolve().parent)
            cfg = all_configs(Path(args.config).resolve(), args.board, Path(work)) if Path(args.config).is_dir() else json.loads(Path(args.config).read_text(encoding="utf-8"))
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
    for text in cfg.get("stage") or []:
        print(text)
    for r in results:
        print(f"{r['state']:<11} {r['name']} ({r['seconds']:.1f} s)")
        lines = condense(r["findings"])
        for text in lines[:8]:
            print(f"    {text}")
        if len(lines) > 8:
            print(f"    ... {len(lines) - 8} more kinds in the report (--out)")
    undone = cfg.get("undone") or []
    for text in undone:
        print(f"NOT DONE    {text}")
    for text in cfg.get("not_checked") or []:
        print(f"NOT CHECKED {text}")
    states = [r["state"] for r in results]
    rc = 1 if "FAIL" in states else 2 if {"UNCHECKABLE", "ERROR"} & set(states) or undone else 0
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.with_name(out.name + ".json").write_text(json.dumps({"verdict": rc, "stage": cfg.get("stage") or [], "results": results, "not_done": undone, "not_checked": cfg.get("not_checked") or []}, indent=1), encoding="utf-8")
        out.with_name(out.name + ".sarif").write_text(json.dumps(to_sarif(results, str(cfg.get("board", args.config))), indent=1), encoding="utf-8")
    print("CHECKS: " + " | ".join(f"{states.count(s)} {s}" for s in ("PASS", "FAIL", "UNCHECKABLE", "ERROR", "SKIPPED") if s in states or s in ("PASS", "FAIL")) + (f" | {len(undone)} NOT DONE" if undone else ""))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
