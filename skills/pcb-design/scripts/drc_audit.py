#!/usr/bin/env python3
"""KiCad DRC/ERC summary, Gerber-to-PCB parity, and 1:1 BOM-to-CPL auditor.

Uses Python 3.10+ standard library only.
Exit codes: 0 clean | 1 violation/mismatch | 2 file/JSON/tool error.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

CRITICAL_WARNINGS = {
    "copper_sliver",
    "connection_width",
    "via_dangling",
    "track_dangling",
    "starved_thermal",
    "holes_co_located",
    "hole_to_hole",
    "shorting_items",
    "clearance",
    "unresolved_variable",
    "silk_over_copper",
}

CRITICAL_ERC_WARNINGS = {
    "pin_not_driven",
    "power_pin_not_driven",
    "hier_label_mismatch",
    "label_dangling",
    "global_label_dangling",
    "unconnected_wire_endpoint",
}

REVIEW_ERC_WARNINGS = {
    "similar_labels",
    "lib_symbol_mismatch",
    "multiple_net_names",
}

DESIGNATOR_HEADERS = ("designator", "designators", "ref", "reference", "parts", "part")
DNP_HEADERS = ("dnp", "do not populate", "not fitted", "do not mount", "do not install")
POPULATE_HEADERS = ("populate", "fitted", "mount", "install")
NOTE_HEADERS = ("note", "status")
DNP_SKIP_VALUES = {"yes", "y", "true", "1", "x", "dnp", "nf", "not fitted", "exclude"}
POPULATE_SKIP_VALUES = {"no", "n", "false", "0", "dnp", "nf", "not fitted", "exclude"}
NOTE_SKIP_VALUES = {"dnp", "do not populate", "not fitted", "nf", "exclude"}
REF_SPLIT_RE = re.compile(r"[,;\s]+")
COPPER_GERBER_EXT_RE = re.compile(r"^\.(gtl|gbl|gm1|g\d{1,2}|gp\d{1,2})$", re.IGNORECASE)


def _err(msg: str, rc: int = 2) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return rc


def find_kicad_cli() -> str | None:
    found = shutil.which("kicad-cli")
    if found:
        return found
    candidates = [
        "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
        r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
        r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
        r"C:\Program Files\KiCad\8.0\bin\kicad-cli.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def written_by_newer(path: Path, cli_version: str) -> str:
    """The KiCad version that wrote a file when it is newer than the installed one, else ''."""
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            m = re.search(r'\(generator_version\s+"(\d+)\.(\d+)', f.read(400))
    except OSError:
        return ""
    have = re.match(r"(\d+)\.(\d+)", cli_version.strip())
    return f"{m[1]}.{m[2]}" if m and have and (int(m[1]), int(m[2])) > (int(have[1]), int(have[2])) else ""


def _fmt_pos(item: dict[str, Any]) -> str:
    pos = item.get("pos") or {}
    if isinstance(pos, dict) and "x" in pos and "y" in pos:
        return f" ({pos['x']:.2f}, {pos['y']:.2f})"
    return ""


def _parse_waive(values: list[str] | None) -> set[str]:
    out: set[str] = set()
    for v in values or []:
        for tok in v.split(","):
            t = tok.strip()
            if t:
                out.add(t)
    return out


def _is_cosmetic(vtype: str) -> bool:
    if vtype == "silk_over_copper":
        return False
    return vtype.startswith("silk_") or vtype == "lib_footprint_mismatch"


def _report_ignored_and_exclusions(kind: str, inp: Path, data: dict[str, Any], project_arg: str | None) -> None:
    """Report ignored rules / exclusions from JSON and adjacent (or --project) .kicad_pro."""
    json_ex = data.get("exclusions") or []
    if json_ex:
        print(f"  [EXCLUSIONS] {len(json_ex)} in report JSON: {', '.join(str(x)[:60] for x in json_ex[:5])}")
    pro_path: Path | None = None
    if project_arg:
        pro_path = Path(project_arg)
    elif inp.suffix.lower() in (".kicad_pcb", ".kicad_sch"):
        cand = inp.with_suffix(".kicad_pro")
        if cand.is_file():
            pro_path = cand
    if not pro_path or not pro_path.is_file():
        return
    try:
        pro = json.loads(pro_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return
    if kind == "drc":
        ds = (pro.get("board") or {}).get("design_settings") or {}
        sev = ds.get("rule_severities") or {}
        ex = ds.get("drc_exclusions") or []
    else:
        erc = pro.get("erc") or {}
        sev = erc.get("rule_severities") or {}
        ex = erc.get("erc_exclusions") or []
    ignored = sorted(k for k, v in sev.items() if str(v).lower() == "ignore")
    if ignored:
        print(f"  [IGNORED RULES] {len(ignored)} in {pro_path.name}: {', '.join(ignored)}")
    if ex:
        print(f"  [EXCLUSIONS] {len(ex)} in {pro_path.name}: {', '.join(str(x)[:60] for x in ex[:5])}")


def cmd_drc(args: argparse.Namespace) -> int:
    inp = Path(args.input)
    if not inp.is_file():
        return _err(f"File not found: {inp}")
    waived = _parse_waive(args.waive)

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        if inp.suffix.lower() == ".kicad_pcb":
            cli = find_kicad_cli()
            if not cli:
                return _err("kicad-cli not found (PATH or standard KiCad path).")
            if args.out_json:
                json_path = Path(args.out_json)
                json_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                tmp_ctx = tempfile.TemporaryDirectory()
                json_path = Path(tmp_ctx.name) / "drc.json"
            if json_path.exists():
                try:
                    json_path.unlink()
                except OSError as exc:
                    return _err(f"Cannot remove stale DRC JSON {json_path}: {exc}")
            proc = subprocess.run(
                [
                    cli, "pcb", "drc",
                    "--format", "json",
                    "--schematic-parity",
                    "--severity-all",
                    "--all-track-errors",
                    "-o", str(json_path),
                    str(inp),
                ],
                capture_output=True,
                text=True,
            )
            combined_out = (proc.stderr + "\n" + proc.stdout).lower()
            if proc.returncode not in (0, 5):
                return _err(f"kicad-cli DRC failed (rc={proc.returncode}): {proc.stderr[-300:]}")
            if "failed to fetch schematic" in combined_out or "error loading schematic" in combined_out:
                return _err("Schematic parity check did not run (missing/unreadable .kicad_sch).")
            if not json_path.is_file():
                return _err(f"kicad-cli DRC produced no output (rc={proc.returncode}): {proc.stderr[-300:]}")
        else:
            json_path = inp
            if args.strict_parity and not args.parity_verified:
                return _err(
                    "Standalone DRC JSON cannot prove --schematic-parity ran. "
                    "Pass .kicad_pcb directly or add --parity-verified."
                )
            if not args.parity_verified:
                print("NOTE: schematic_parity=[] in standalone JSON cannot prove --schematic-parity ran.")

        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return _err(f"Could not read DRC JSON: {exc}")
        if not isinstance(data, dict) or not isinstance(data.get("violations"), list):
            return _err("Invalid KiCad DRC JSON format (missing 'violations' list).")

        violations = data.get("violations") or []
        unconnected = data.get("unconnected_items")
        parity = data.get("schematic_parity")
        if not isinstance(unconnected, list) or not isinstance(parity, list):
            return _err("Invalid KiCad DRC JSON format (missing 'unconnected_items'/'schematic_parity').")

        renamed = [p for p in parity if p.get("type") == "net_conflict"] if args.same_nets else []
        parity = [p for p in parity if p not in renamed]
        errors = [v for v in violations if v.get("severity") == "error"]
        crit_active = [
            v for v in violations
            if v.get("severity") != "error"
            and v.get("type") in CRITICAL_WARNINGS
            and v.get("type") not in waived
        ]
        crit_waived = [
            v for v in violations
            if v.get("severity") != "error"
            and v.get("type") in CRITICAL_WARNINGS
            and v.get("type") in waived
        ]
        cosmetic = [
            v for v in violations
            if v.get("severity") != "error"
            and _is_cosmetic(str(v.get("type", "")))
        ]
        other_warn = [
            v for v in violations
            if v.get("severity") != "error"
            and v.get("type") not in CRITICAL_WARNINGS
            and not _is_cosmetic(str(v.get("type", "")))
        ]

        counts = Counter(str(v.get("type", "?")) for v in violations)
        print(
            f"DRC SUMMARY: {len(errors)} errors | {len(unconnected)} unconnected | {len(parity)} schematic parity | "
            f"{len(crit_active)} critical warnings | {len(crit_waived)} waived | {len(other_warn)} other | {len(cosmetic)} cosmetic"
        )
        if counts:
            print("  Types:", ", ".join(f"{k}:{v}" for k, v in sorted(counts.items())))

        for v in errors:
            items = v.get("items") or []
            loc = _fmt_pos(items[0]) if items else ""
            print(f"  [ERROR] {v.get('type')}{loc}: {v.get('description', '')}")
        for u in unconnected:
            items = u.get("items") or []
            desc = " <-> ".join(str(i.get("description", ""))[:50] + _fmt_pos(i) for i in items[:2])
            print(f"  [UNCONNECTED] {desc}")
        for p in parity:
            items = p.get("items") or []
            loc = _fmt_pos(items[0]) if items else ""
            print(f"  [PARITY] {p.get('type')}{loc}: {p.get('description', '')}")
        if renamed:
            print(f"  [REVIEW] net_conflict: {len(renamed)} pad(s) carry another net name than the schematic, but pcb_audit.py parity found the same connections")
        for v in crit_active:
            items = v.get("items") or []
            loc = _fmt_pos(items[0]) if items else ""
            print(f"  [CRITICAL WARNING] {v.get('type')}{loc}: {v.get('description', '')}")
        for v in crit_waived:
            print(f"  [WAIVED] {v.get('type')}: {v.get('description', '')[:80]}")
        old_fill = [v for v in errors if v.get("type") in ("clearance", "shorting_items", "hole_clearance", "copper_edge_clearance") and sum(str(i.get("description", "")).startswith("Zone") for i in v.get("items") or []) == 1]
        if old_fill:
            print(f"  [REVIEW] zone-fill: {len(old_fill)} of these errors are between a copper area and something else. KiCad's own filler keeps that distance, so the fill in the file is probably older than the layout or its rules: "
                  "fill all areas again (key B), save, and repeat DRC before judging them; until then an export carries the old fill too")

        _report_ignored_and_exclusions("drc", inp, data, args.project)
        failed = bool(errors or unconnected or parity or crit_active)
        print("RESULT:", "VIOLATIONS FOUND" if failed else "CLEAN")
        return 1 if failed else 0
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def cmd_erc(args: argparse.Namespace) -> int:
    inp = Path(args.input)
    if not inp.is_file():
        return _err(f"File not found: {inp}")
    waived = _parse_waive(args.waive)
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        if inp.suffix.lower() == ".kicad_sch":
            cli = find_kicad_cli()
            if not cli:
                return _err("kicad-cli not found.")
            tmp_ctx = tempfile.TemporaryDirectory()
            json_path = Path(tmp_ctx.name) / "erc.json"
            proc = subprocess.run(
                [cli, "sch", "erc", "--format", "json", "--severity-all", "-o", str(json_path), str(inp)],
                capture_output=True,
                text=True,
            )
            if not json_path.is_file():
                return _err(f"kicad-cli ERC produced no output (rc={proc.returncode}): {proc.stderr[-300:]}")
        else:
            json_path = inp

        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return _err(f"Could not read ERC JSON: {exc}")
        if not isinstance(data, dict):
            return _err("Invalid KiCad ERC JSON format.")

        violations: list[dict[str, Any]] = []
        if isinstance(data.get("violations"), list):
            violations.extend(data["violations"])
        if isinstance(data.get("sheets"), list):
            for sh in data["sheets"]:
                if isinstance(sh, dict) and isinstance(sh.get("violations"), list):
                    for v in sh["violations"]:
                        vv = dict(v)
                        vv.setdefault("_sheet", sh.get("path", "/"))
                        violations.append(vv)
        elif not isinstance(data.get("violations"), list):
            return _err("Invalid KiCad ERC JSON format (missing 'sheets'/'violations').")

        errors = [v for v in violations if v.get("severity") == "error"]
        warns = [v for v in violations if v.get("severity") != "error"]
        crit_active = [v for v in warns if v.get("type") in CRITICAL_ERC_WARNINGS and v.get("type") not in waived]
        crit_waived = [v for v in warns if v.get("type") in CRITICAL_ERC_WARNINGS and v.get("type") in waived]
        review_warns = [v for v in warns if v.get("type") in REVIEW_ERC_WARNINGS]
        w_counts = Counter(str(v.get("type", "?")) for v in warns)
        print(
            f"ERC SUMMARY: {len(errors)} errors | {len(warns)} warnings | "
            f"{len(crit_active)} critical warnings | {len(crit_waived)} waived | {len(review_warns)} review"
        )
        if w_counts:
            print("  Warning types:", ", ".join(f"{k}:{v}" for k, v in sorted(w_counts.items())))
        for v in errors:
            items = v.get("items") or []
            loc = _fmt_pos(items[0]) if items else ""
            sh = v.get("_sheet", "")
            who = "; ".join(str(i.get("description", "")) for i in items[:3])
            print(f"  [ERROR] {sh} {v.get('type')}{loc}: {v.get('description', '')}" + (f" ({who})" if who else ""))
        for v in crit_active:
            items = v.get("items") or []
            loc = _fmt_pos(items[0]) if items else ""
            sh = v.get("_sheet", "")
            print(f"  [CRITICAL WARNING] {sh} {v.get('type')}{loc}: {v.get('description', '')}")
        for v in crit_waived:
            print(f"  [WAIVED] {v.get('type')}: {v.get('description', '')[:80]}")
        for kind, n in Counter(str(v.get("type")) for v in review_warns if str(v.get("type")).startswith("lib_")).items():
            print(f"  [REVIEW] {kind}: {n} symbol(s)")
        for v in (v for v in review_warns if not str(v.get("type")).startswith("lib_")):
            items = v.get("items") or []
            loc = _fmt_pos(items[0]) if items else ""
            sh = v.get("_sheet", "")
            print(f"  [REVIEW] {sh} {v.get('type')}{loc}: {v.get('description', '')}")
        _report_ignored_and_exclusions("erc", inp, data, args.project)
        failed = bool(errors or crit_active)
        print("RESULT:", "VIOLATIONS FOUND" if failed else "CLEAN")
        return 1 if failed else 0
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _detect_pcb_layers(pcb_path: Path) -> list[str]:
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"\(layers\s+(.*?)\n\s*\)", text, re.DOTALL)
    if not m:
        return ["F.Cu", "B.Cu", "Edge.Cuts"]
    cu_layers: list[str] = []
    has_edge = False
    for lm in re.finditer(r'\(\d+\s+"([^"]+)"\s+\w+', m.group(1)):
        name = lm.group(1)
        if name == "F.Cu" or name == "B.Cu" or re.fullmatch(r"In\d+\.Cu", name):
            cu_layers.append(name)
        elif name == "Edge.Cuts":
            has_edge = True
    if not cu_layers:
        cu_layers = ["F.Cu", "B.Cu"]
    if has_edge:
        cu_layers.append("Edge.Cuts")
    return cu_layers


def _gerber_role(path: Path) -> str:
    """Layer a Gerber X2 file says it is ('Copper,L1,Top'), whatever its name; '' when it does not say."""
    with path.open("rb") as f:
        m = re.search(rb"TF\.FileFunction,([^*]+)\*", f.read(4000))
    return m[1].decode("ascii", "replace") if m else ""


def _normalize_gerber(raw_bytes: bytes) -> list[str]:
    text = raw_bytes.decode("utf-8", errors="replace")
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith(("%TF", "G04")):
            continue
        out.append(line.rstrip())
    return out


def _safe_extract_zip(zip_path: Path, dst: Path) -> None:
    dst_res = dst.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            target = (dst / Path(info.filename).name).resolve()
            if not target.is_relative_to(dst_res):
                raise ValueError(f"Unsafe path inside zip: {info.filename}")
            target.write_bytes(zf.read(info))


def cmd_gerber_match(args: argparse.Namespace) -> int:
    pcb = Path(args.board)
    target = Path(args.gerber)
    if not pcb.is_file():
        return _err(f"PCB not found: {pcb}")
    if not target.exists():
        return _err(f"Gerber directory or zip not found: {target}")
    cli = find_kicad_cli()
    if not cli:
        return _err("kicad-cli not found.")

    layers = [x.strip() for x in args.layers.split(",") if x.strip()] if args.layers else _detect_pcb_layers(pcb)
    if not layers:
        return _err("No copper/outline layers found to compare.")

    with tempfile.TemporaryDirectory() as tmp_s:
        tmp = Path(tmp_s)
        fresh_dir = tmp / "fresh"
        fresh_dir.mkdir()
        cmd = [cli, "pcb", "export", "gerbers", "--layers", ",".join(layers)]
        if args.use_drill_file_origin:
            cmd.append("--use-drill-file-origin")
        cmd.extend(["-o", str(fresh_dir) + os.sep, str(pcb)])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        fresh_files = [p for p in sorted(fresh_dir.iterdir()) if p.is_file() and p.suffix.lower() != ".gbrjob"]
        if proc.returncode != 0 or not fresh_files:
            newer = written_by_newer(pcb, subprocess.run([cli, "version"], capture_output=True, text=True).stdout.strip())
            return _err(f"the board was written by KiCad {newer}, and the installed kicad-cli cannot open it: compare the Gerbers with KiCad {newer}" if newer else f"kicad-cli gerber export failed (rc={proc.returncode}): {proc.stderr[-300:]}")

        if target.is_file() and target.suffix.lower() == ".zip":
            cmp_dir = tmp / "target"
            cmp_dir.mkdir()
            try:
                _safe_extract_zip(target, cmp_dir)
            except (zipfile.BadZipFile, ValueError, OSError) as exc:
                return _err(f"Could not extract zip: {exc}")
        elif target.is_dir():
            cmp_dir = target
        else:
            return _err(f"Not a Gerber directory or .zip file: {target}")

        target_files = [p for p in sorted(cmp_dir.rglob("*")) if p.is_file() and p.suffix.lower() != ".gbrjob"]
        by_ext: dict[str, list[Path]] = {}
        for tp in target_files:
            by_ext.setdefault(tp.suffix.lower(), []).append(tp)

        mismatches = 0
        matched = 0
        matched_paths: set[Path] = set()
        by_role: dict[str, list[Path]] = {}
        for tp in target_files:
            if role := _gerber_role(tp):
                by_role.setdefault(role, []).append(tp)
        for fp in fresh_files:
            ext = fp.suffix.lower()
            candidates = by_role.get(_gerber_role(fp) or "", []) or by_ext.get(ext, [])
            if not candidates:
                print(f"  [MISSING]  {ext} (source: {fp.name})")
                mismatches += 1
                continue
            cand = candidates[0]
            if len(candidates) > 1:
                for c in candidates:
                    if fp.stem.split("-")[-1] in c.stem:
                        cand = c
                        break
            matched_paths.add(cand)
            a = _normalize_gerber(fp.read_bytes())
            b = _normalize_gerber(cand.read_bytes())
            if a == b:
                print(f"  [MATCH]    {ext:5} ({cand.name}, {len(a)} lines)")
                matched += 1
            else:
                print(f"  [MISMATCH] {ext:5} ({cand.name}: fresh {len(a)} vs package {len(b)} lines)")
                mismatches += 1

        if not args.layers:
            for tp in target_files:
                if tp not in matched_paths and COPPER_GERBER_EXT_RE.match(tp.suffix):
                    print(f"  [EXTRA]    {tp.suffix.lower():5} ({tp.name} not present in fresh export)")
                    mismatches += 1

        print(f"GERBER MATCH: {matched} match | {mismatches} missing/different/extra | layers: {','.join(layers)}")
        return 1 if mismatches else 0


def _read_csv_auto(path: Path) -> tuple[list[str], list[list[str]]]:
    text = path.read_text(encoding="utf-8-sig")
    sample = "\n".join(text.splitlines()[:10])
    delim = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delim = dialect.delimiter
    except csv.Error:
        first = text.splitlines()[0] if text.splitlines() else ""
        if first.count(";") > first.count(","):
            delim = ";"
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    if not rows:
        return [], []
    return [h.strip() for h in rows[0]], rows[1:]


def _find_col(headers: list[str], candidates: tuple[str, ...], exclude_substrings: tuple[str, ...] = ()) -> int | None:
    norm = [h.strip().lower() for h in headers]
    for cand in candidates:
        for idx, h in enumerate(norm):
            if exclude_substrings and any(ex in h for ex in exclude_substrings):
                continue
            if h == cand:
                return idx
    for cand in candidates:
        for idx, h in enumerate(norm):
            if exclude_substrings and any(ex in h for ex in exclude_substrings):
                continue
            if cand in h:
                return idx
    return None


def _extract_refs(path: Path, skip_dnp: bool = True) -> set[str]:
    headers, rows = _read_csv_auto(path)
    if not headers:
        raise ValueError(f"Empty CSV: {path}")
    d_idx = _find_col(headers, DESIGNATOR_HEADERS)
    if d_idx is None:
        raise ValueError(f"Designator/Reference column not found ({path}): {headers}")
    dnp_idx = _find_col(headers, DNP_HEADERS) if skip_dnp else None
    pop_idx = _find_col(headers, POPULATE_HEADERS, exclude_substrings=("not", "dnp")) if skip_dnp else None
    note_idx = _find_col(headers, NOTE_HEADERS) if skip_dnp else None
    refs: set[str] = set()
    for row in rows:
        if d_idx >= len(row):
            continue
        skip = False
        if dnp_idx is not None and dnp_idx < len(row) and row[dnp_idx].strip().lower() in DNP_SKIP_VALUES:
            skip = True
        if pop_idx is not None and pop_idx < len(row) and row[pop_idx].strip().lower() in POPULATE_SKIP_VALUES:
            skip = True
        if note_idx is not None and note_idx < len(row) and row[note_idx].strip().lower() in NOTE_SKIP_VALUES:
            skip = True
        if skip:
            continue
        cell = row[d_idx].strip()
        for tok in REF_SPLIT_RE.split(cell):
            t = tok.strip()
            if t:
                refs.add(t)
    return refs


def cmd_bom_cpl_match(args: argparse.Namespace) -> int:
    bom_p, cpl_p = Path(args.bom), Path(args.cpl)
    for p in (bom_p, cpl_p):
        if not p.is_file():
            return _err(f"File not found: {p}")
    try:
        bom = _extract_refs(bom_p, skip_dnp=True)
        cpl = _extract_refs(cpl_p, skip_dnp=False)
        hand: set[str] = set()
        if args.hand_solder:
            hp = Path(args.hand_solder)
            if not hp.is_file():
                return _err(f"--hand-solder file not found: {hp}")
            hand = _extract_refs(hp, skip_dnp=False)
    except (OSError, UnicodeError, ValueError) as exc:
        return _err(str(exc))

    if not bom or not cpl:
        return _err(f"Empty reference list (bom={len(bom)}, cpl={len(cpl)}).")

    bom_smt = bom - hand
    only_bom = sorted(bom_smt - cpl)
    only_cpl = sorted(cpl - bom_smt)
    in_both = sorted(cpl & hand)

    print(
        f"BOM-CPL MATCH: BOM={len(bom)} | HAND={len(hand)} | EXPECTED_CPL={len(bom_smt)} | "
        f"CPL={len(cpl)} | only_bom={len(only_bom)} | only_cpl={len(only_cpl)}"
    )
    if only_bom:
        print("  Only in BOM:", ", ".join(only_bom[:30]) + (" ..." if len(only_bom) > 30 else ""))
    if only_cpl:
        print("  Only in CPL:", ", ".join(only_cpl[:30]) + (" ..." if len(only_cpl) > 30 else ""))
    if in_both:
        print("  In both CPL and --hand-solder:", ", ".join(in_both[:20]))

    failed = bool(only_bom or only_cpl or in_both)
    print("RESULT:", "MISMATCH FOUND" if failed else "1:1 CLEAN")
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_drc = sub.add_parser("drc", help="Summarize KiCad DRC JSON or .kicad_pcb including critical warnings.")
    p_drc.add_argument("input", help="DRC .json report or .kicad_pcb")
    p_drc.add_argument("--waive", action="append", default=[], help="Critical warning type to waive (repeatable)")
    p_drc.add_argument("--out-json", default=None, help="Output DRC JSON path when input is .kicad_pcb")
    p_drc.add_argument("--strict-parity", action="store_true", help="Fail rc=2 on standalone JSON unless --parity-verified")
    p_drc.add_argument("--parity-verified", action="store_true", help="Attest standalone DRC JSON was exported with --schematic-parity")
    p_drc.add_argument("--project", default=None, help="Optional .kicad_pro to report ignored rules and exclusions")
    p_drc.add_argument("--same-nets", action="store_true", help="pcb_audit.py parity found the same connections: another net name on a pad is no error")
    p_drc.set_defaults(func=cmd_drc)

    p_erc = sub.add_parser("erc", help="Summarize KiCad ERC JSON or .kicad_sch.")
    p_erc.add_argument("input", help="ERC .json report or .kicad_sch")
    p_erc.add_argument("--waive", action="append", default=[], help="Critical ERC warning type to waive (repeatable)")
    p_erc.add_argument("--project", default=None, help="Optional .kicad_pro to report ignored rules and exclusions")
    p_erc.set_defaults(func=cmd_erc)

    p_g = sub.add_parser("gerber-match", help="Re-export Gerbers from .kicad_pcb and compare against package.")
    p_g.add_argument("board", help="Source .kicad_pcb")
    p_g.add_argument("gerber", help="Gerber directory or .zip archive")
    p_g.add_argument("--layers", default=None, help="Comma-separated layer list (auto-detected if omitted)")
    p_g.add_argument("--use-drill-file-origin", action="store_true", help="Match packages exported with --use-drill-file-origin")
    p_g.set_defaults(func=cmd_gerber_match)

    p_bc = sub.add_parser("bom-cpl-match", help="Compare BOM and CPL designators 1:1.")
    p_bc.add_argument("bom", help="BOM CSV")
    p_bc.add_argument("cpl", help="CPL / pick-and-place CSV")
    p_bc.add_argument("--hand-solder", default=None, help="Hand-soldered / non-assembly parts CSV")
    p_bc.set_defaults(func=cmd_bom_cpl_match)

    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = build_parser()
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
