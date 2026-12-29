#!/usr/bin/env python3
"""JLCPCB CPL rotation/centroid fixer, orientation audit generator & LCSC BOM checker.

Uses Python 3.10+ standard library only.
Exit codes: 0 clean | 1 mismatch | 2 input/file/unit error.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Curated from open-source JLCPCB correction tables (JLCKicadTools & Fabrication-Toolkit).
DEFAULT_ROT_TABLE: list[tuple[str, float, str]] = [
    (r"SOT-23(-\d)?$", 180.0, "open tables (verify in preview)"),
    (r"TSOT-23", 180.0, "two tables"),
    (r"SOIC-", 270.0, "two tables"),
    (r"SOP-8_", 270.0, "two tables"),
    (r"HSOP-8", 270.0, "mapped like SOIC"),
    (r"TSSOP-", 270.0, "two tables"),
    (r"LQFP-", 270.0, "two tables"),
    (r"QFN-|DFN-|Texas_RHA", 270.0, "QFN/DFN table"),
    (r"TDSON-8-1", 270.0, "two tables"),
    (r"VSSOP", 180.0, "two tables"),
    (r"USB_C_Receptacle_HRO", 180.0, "single table"),
    (r"JST_GH_SM", 180.0, "two tables"),
    (r"Bosch_LGA-", 90.0, "single table"),
]
PASSIVE_RE = re.compile(r"^(R_\d|C_\d|L_|Fuse_|R_Axial|R_Shunt|SW_Push|Buzzer|Crystal)")
LCSC_RE = re.compile(r"\bC\d{4,}\b")
UNIT_MULT = {"R": 1.0, "r": 1.0, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "n": 1e-9, "p": 1e-12, "k": 1e3, "K": 1e3, "M": 1e6}
# Unofficial JLCPCB/LCSC web-catalog JSON endpoint (verify on official quotes; stops on HTTP 403).
JLC_API = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList/v2"
USER_AGENT = "hardware-engineering-skills/1.0 (+https://github.com/bytarik/hardware-engineering-skills)"


def _err(msg: str, rc: int = 2) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return rc


def _read_csv_auto(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    if not lines:
        return [], []
    sample = "\n".join(lines[:10])
    delim = ","
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        if lines[0].count(";") > lines[0].count(","):
            delim = ";"
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    headers = [h.strip() for h in (reader.fieldnames or [])]
    rows: list[dict[str, str]] = []
    for raw in reader:
        rows.append({(k or "").strip(): (v or "").strip() for k, v in raw.items()})
    return headers, rows


def _col(headers: list[str], names: tuple[str, ...]) -> str | None:
    low = {h.lower(): h for h in headers}
    for n in names:
        if n in low:
            return low[n]
    for n in names:
        for lh, orig in low.items():
            if n in lh:
                return orig
    return None


def _lookup_delta(pkg: str, table: list[tuple[str, float, str]]) -> tuple[float, str]:
    short = pkg.split(":")[-1]
    for pat, delta, src in table:
        if re.search(pat, short):
            return delta, src
    return 0.0, ("non-polarized" if PASSIVE_RE.match(short) else "no table entry")


def _compass_dir(dx: float, dy: float) -> str:
    s = max(abs(dx), abs(dy))
    if s < 1e-6:
        return "center"
    parts: list[str] = []
    if dy < -0.4 * s:
        parts.append("top")
    elif dy > 0.4 * s:
        parts.append("bottom")
    if dx < -0.4 * s:
        parts.append("left")
    elif dx > 0.4 * s:
        parts.append("right")
    return "-".join(parts) or "center"


def _load_pcb_helpers(pcb_path: Path):
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import pcb_audit  # type: ignore[import-not-found]
    return pcb_audit.load_board(pcb_path)


def cmd_cpl_fix(args: argparse.Namespace) -> int:
    pos_p = Path(args.pos)
    if not pos_p.is_file():
        return _err(f"KiCad pos CSV not found: {pos_p}")

    table = list(DEFAULT_ROT_TABLE)
    if args.override:
        ov_p = Path(args.override)
        if not ov_p.is_file():
            return _err(f"--override CSV not found: {ov_p}")
        ov_h, ov_rows = _read_csv_auto(ov_p)
        p_col, d_col, s_col = _col(ov_h, ("pattern",)), _col(ov_h, ("delta_deg", "delta")), _col(ov_h, ("source", "note"))
        if not p_col or not d_col:
            return _err("--override CSV requires 'pattern' and 'delta_deg' columns.")
        extra: list[tuple[str, float, str]] = []
        for r in ov_rows:
            if not r.get(p_col):
                continue
            try:
                extra.append((r[p_col], float(r[d_col]), r.get(s_col, "override") if s_col else "override"))
            except ValueError:
                return _err(f"Invalid delta_deg: {r.get(d_col)!r}")
        table = extra + table

    headers, rows = _read_csv_auto(pos_p)
    ref_c = _col(headers, ("ref", "designator", "reference"))
    val_c = _col(headers, ("val", "value", "comment"))
    pkg_c = _col(headers, ("package", "footprint"))
    x_c = _col(headers, ("posx", "mid x", "x"))
    y_c = _col(headers, ("posy", "mid y", "y"))
    rot_c = _col(headers, ("rot", "rotation"))
    side_c = _col(headers, ("side", "layer"))
    if not all((ref_c, pkg_c, x_c, y_c, rot_c)):
        return _err(f"Missing KiCad pos columns. Found: {headers}")

    board = None
    if args.pcb:
        pcb_p = Path(args.pcb)
        if not pcb_p.is_file():
            return _err(f"--pcb not found: {pcb_p}")
        try:
            board = _load_pcb_helpers(pcb_p)
        except (OSError, UnicodeError, ValueError) as exc:
            return _err(f"Could not read PCB: {exc}")

    # Unit safety check: reject inch-exported pos files (~25.4x smaller than PCB span).
    if board is not None:
        common_pos: list[tuple[float, float]] = []
        common_pcb: list[tuple[float, float]] = []
        for row in rows:
            ref = row[ref_c]  # type: ignore[index]
            fp = board.footprints.get(ref)
            if fp is None:
                continue
            try:
                common_pos.append((float(row[x_c]), float(row[y_c])))  # type: ignore[index]
                common_pcb.append((fp.fx, fp.fy))
            except ValueError:
                continue
        if len(common_pos) >= 2:
            span_pos = max(
                max(p[0] for p in common_pos) - min(p[0] for p in common_pos),
                max(p[1] for p in common_pos) - min(p[1] for p in common_pos),
            )
            span_pcb = max(
                max(p[0] for p in common_pcb) - min(p[0] for p in common_pcb),
                max(p[1] for p in common_pcb) - min(p[1] for p in common_pcb),
            )
            if span_pos > 0 and span_pcb > 1.0:
                ratio = span_pcb / span_pos
                if 20.0 <= ratio <= 30.0:
                    return _err(
                        f"UNIT ERROR: pos span is {ratio:.1f}x smaller than PCB (likely INCHES!). "
                        "Re-export using kicad-cli pcb export pos --units mm."
                    )

    out_rows: list[list[str]] = []
    orient_rows: list[list[str]] = []
    for row in rows:
        ref = row[ref_c]  # type: ignore[index]
        val = row.get(val_c, "") if val_c else ""
        pkg = row[pkg_c]  # type: ignore[index]
        raw_side = (row.get(side_c, "top") if side_c else "top").lower()
        layer = "Bottom" if raw_side in ("bottom", "back", "b.cu") else "Top"
        if args.side != "both" and layer != args.side:
            continue
        try:
            px = float(row[x_c])  # type: ignore[index]
            py = float(row[y_c])  # type: ignore[index]
            rot = float(row[rot_c]) % 360.0  # type: ignore[index]
        except ValueError:
            return _err(f"Invalid numeric field ({ref}): x={row[x_c]!r}, y={row[y_c]!r}, rot={row[rot_c]!r}")

        cx_off, cy_off = 0.0, 0.0
        pin1_dir = "-"
        if board is not None and ref in board.footprints:
            fp = board.footprints[ref]
            if fp.pads:
                xs = [p.wx for p in fp.pads]
                ys = [p.wy for p in fp.pads]
                mx, my = (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
                dx_w, dy_w = mx - fp.fx, my - fp.fy
                if math.hypot(dx_w, dy_w) > 0.25:
                    cx_off = dx_w
                    cy_off = -dy_w  # PCB y-down vs pos y-up
                p1 = [p for p in fp.pads if p.num == "1"]
                if p1:
                    p1x = statistics.mean(p.wx for p in p1) - mx
                    p1y = statistics.mean(p.wy for p in p1) - my
                    pin1_dir = _compass_dir(p1x, p1y)

        delta, src = _lookup_delta(pkg, table)
        if layer == "Bottom":
            # Matches JLCKicadTools: (-(rot - delta) + 180) % 360 == (-rot + 180 + delta) % 360
            final_rot = (-rot + 180.0 + delta) % 360.0
            rot_note = f"B:(-rot+180+{delta:g})"
        else:
            final_rot = (rot + delta) % 360.0
            rot_note = f"+{delta:g}"
        out_rows.append([ref, f"{px + cx_off:.4f}", f"{py + cy_off:.4f}", layer, f"{final_rot:.0f}"])
        if src != "non-polarized":
            short = pkg.split(":")[-1]
            marker = "cathode" if short.startswith(("D_", "LED_")) else ("positive" if short.startswith("CP_") else "pin 1")
            orient_rows.append([ref, val, short[:40], layer, f"{marker}: {pin1_dir}", rot_note, src, ""])

    out_p = Path(args.out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with out_p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        w.writerows(out_rows)

    if args.orientation_out:
        op = Path(args.orientation_out)
        op.parent.mkdir(parents=True, exist_ok=True)
        with op.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Designator", "Value", "Package", "Side", "Board Orientation", "Added Rotation", "Source", "Preview Verified"])
            w.writerows(orient_rows)

    print(f"CPL READY: {out_p} ({len(out_rows)} parts | orientation checks: {len(orient_rows)})")
    return 0


def _parse_val_num(text: str) -> float | None:
    # IEC 60062 letter-as-decimal notation first (no inner spaces: 4k7 -> 4700, 0R1 -> 0.1, 4u7F -> 4.7e-6).
    mi = re.match(r"^\s*(\d+)([RrKkMmUuµnp])(\d+)(?:\s*(?:[FfHhΩ]|ohm))?(?=$|[^A-Za-z0-9])", text)
    if mi:
        sym = mi.group(2)
        if sym in UNIT_MULT:
            try:
                return float(f"{mi.group(1)}.{mi.group(3)}") * UNIT_MULT[sym]
            except ValueError:
                return None
    m = re.match(r"^\s*([\d.,]+)\s*(m|u|µ|n|p|k|K|M|R|r)?", text)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ".")) * UNIT_MULT.get(m.group(2) or "", 1.0)
    except ValueError:
        return None


def _tier_price(rec: dict[str, Any], qty: int) -> float | None:
    prices = sorted(rec.get("componentPrices") or [], key=lambda q: q.get("startNumber", 0))
    if not prices:
        return None
    chosen = prices[0].get("productPrice")
    for tier in prices:
        if qty >= int(tier.get("startNumber", 0)):
            chosen = tier.get("productPrice")
    return float(chosen) if chosen is not None else None


def _fetch_lcsc(code: str) -> dict[str, Any] | None:
    payload = json.dumps({"keyword": code, "currentPage": 1, "pageSize": 5}).encode("utf-8")
    req = urllib.request.Request(
        JLC_API, data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    last_err: Exception | None = None
    for i in range(6):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            items = ((data.get("data") or {}).get("componentPageInfo") or {}).get("list") or []
            return next((x for x in items if x.get("componentCode") == code), None)
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code != 429 or i == 5:
                break
            time.sleep(4 * (i + 1))
        except Exception as exc:
            last_err = exc
            break
    if last_err:
        if isinstance(last_err, urllib.error.HTTPError) and last_err.code == 403:
            print(f"WARNING: HTTP 403 from unofficial catalog endpoint ({code}) -- do not bypass; use --mock-json or manual check.", file=sys.stderr)
        else:
            print(f"WARNING: API error ({code}): {last_err}", file=sys.stderr)
    return None


def cmd_lcsc_check(args: argparse.Namespace) -> int:
    bom_p = Path(args.bom)
    if not bom_p.is_file():
        return _err(f"BOM not found: {bom_p}")
    if args.qty <= 0 or args.min_stock_mult < 0:
        return _err("--qty must be > 0 and --min-stock-mult >= 0.")

    headers, rows = _read_csv_auto(bom_p)
    lcsc_c = _col(headers, ("lcsc part #", "lcsc", "lcsc_code"))
    ref_c = _col(headers, ("designator", "designators", "ref", "reference", "parts", "part"))
    val_c = _col(headers, ("comment", "value"))
    fp_c = _col(headers, ("footprint", "package"))
    mpn_c = _col(headers, ("mpn", "manufacturer part", "model"))
    if not lcsc_c or not ref_c:
        return _err(f"BOM requires LCSC and Designator columns. Found: {headers}")

    mock_data: dict[str, Any] | None = None
    if args.mock_json:
        mp = Path(args.mock_json)
        if not mp.is_file():
            return _err(f"--mock-json not found: {mp}")
        try:
            mock_data = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return _err(f"Invalid --mock-json: {exc}")

    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_code = row.get(lcsc_c, "")
        m = LCSC_RE.search(raw_code)
        if not m:
            continue
        code = m.group(0)
        refs = [t for t in re.split(r"[,;\s]+", row.get(ref_c, "")) if t]
        if not refs:
            continue
        g = groups.setdefault(code, {
            "refs": [],
            "val": row.get(val_c, "") if val_c else "",
            "fp": row.get(fp_c, "") if fp_c else "",
            "mpn": row.get(mpn_c, "") if mpn_c else "",
        })
        g["refs"].extend(refs)

    if not groups:
        return _err("No valid LCSC codes (Cxxxxx) found in BOM.")

    issues = 0
    stock_warns = 0
    extended = 0
    total_usd = 0.0
    pareto: list[tuple[float, str, str, int]] = []
    report_items: list[dict[str, Any]] = []

    for code, g in sorted(groups.items()):
        qty_per_board = len(g["refs"])
        rec = mock_data.get(code) if mock_data is not None else _fetch_lcsc(code)
        item_issues: list[str] = []
        if not isinstance(rec, dict):
            print(f"[ERROR] {code} ({','.join(g['refs'][:4])}): JLCPCB/LCSC record not found")
            issues += 1
            report_items.append({"lcsc": code, "issues": ["missing_record"]})
            continue

        model = str(rec.get("componentModelEn") or "")
        spec = str(rec.get("componentSpecificationEn") or "")
        desc = str(rec.get("describe") or "") + " " + " ".join(
            f"{a.get('attribute_name_en')}={a.get('attribute_value_name')}"
            for a in (rec.get("attributes") or []) if isinstance(a, dict)
        )
        stock = int(rec.get("stockCount") or 0)
        lib_type = str(rec.get("componentLibraryType") or "").lower()
        if lib_type and lib_type != "base":
            extended += 1

        # 1) Clone / MPN mismatch
        if "(" in model and ")" in model:
            bom_mpn = g["mpn"] or g["val"]
            paren = model[model.find("(") + 1 : model.find(")")].strip()
            if paren and paren.lower() not in bom_mpn.lower():
                item_issues.append(f"suspected clone/alternate vendor: '{model}' vs BOM '{bom_mpn}'")
        if g["mpn"]:
            a_norm = re.sub(r"\W", "", model).lower()[:10]
            b_norm = re.sub(r"\W", "", g["mpn"]).lower()[:10]
            if a_norm and b_norm and a_norm != b_norm:
                item_issues.append(f"MPN mismatch: catalog='{model}' vs BOM='{g['mpn']}'")

        # 2) Package size
        fp_m = re.search(r"(?:^|[_:\s])(0402|0603|0805|1206|1210|1812|2512|2920)(?:$|[_:\s])", g["fp"])
        if fp_m and fp_m.group(1) not in spec.replace(" ", ""):
            item_issues.append(f"package mismatch: BOM '{fp_m.group(1)}' vs catalog '{spec}'")

        # 3) R/C value & voltage rating
        lead_ref = g["refs"][0]
        if lead_ref[:1] in ("R", "C") and not lead_ref.startswith(("TH", "RV")) and g["val"]:
            v_bom = _parse_val_num(g["val"])
            if v_bom and v_bom > 0:
                vm = (
                    re.search(r"([\d.]+)\s*(m|k|M)?\s*(?:Ω|ohm)", desc, re.IGNORECASE)
                    if lead_ref[0] == "R"
                    else re.search(r"([\d.]+)\s*(u|µ|n|p)F", desc, re.IGNORECASE)
                )
                if vm:
                    v_rec = _parse_val_num(vm.group(1) + (vm.group(2) or ""))
                    if v_rec and abs(v_rec / v_bom - 1.0) > 0.02:
                        item_issues.append(f"value mismatch: BOM '{g['val']}' vs catalog '{vm.group(0)}'")
            hv = re.search(r"(\d+(?:\.\d+)?)\s*V", g["val"])
            kv = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*V\b", desc)]
            if hv and kv and max(kv) < float(hv.group(1)):
                item_issues.append(f"voltage rating too low: BOM {hv.group(1)} V vs catalog max {max(kv)} V")

        # 4) Stock
        need = args.qty * qty_per_board * args.min_stock_mult
        if stock < need:
            stock_warns += 1
            print(f"[STOCK] {code} {model[:28]}: stock={stock} < target={need} ({args.qty} boards x {qty_per_board} x {args.min_stock_mult})")

        # 5) Price
        unit_p = _tier_price(rec, args.qty * qty_per_board)
        line_usd = (unit_p * qty_per_board) if unit_p is not None else 0.0
        total_usd += line_usd
        pareto.append((line_usd, code, model, qty_per_board))

        if item_issues:
            issues += 1
            print(f"[ERROR] {code} ({lead_ref}): " + "; ".join(item_issues))
        report_items.append({
            "lcsc": code, "model": model, "qty_per_board": qty_per_board,
            "stock": stock, "unit_usd": unit_p, "line_usd": round(line_usd, 4),
            "issues": item_issues,
        })

    print(
        f"LCSC SUMMARY: {len(groups)} unique | {extended} extended | {issues} critical errors | "
        f"{stock_warns} low stock | unit BOM: ${total_usd:.2f} (@{args.qty} qty)"
    )
    print("  Top 5 Pareto:")
    for line_usd, code, model, q in sorted(pareto, reverse=True)[:5]:
        print(f"    {code} {model[:28]:28} x{q:<3} = ${line_usd:.3f}")

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(
            json.dumps({"qty": args.qty, "total_usd": round(total_usd, 4), "items": report_items}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return 1 if (issues or (stock_warns and not args.allow_low_stock)) else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_cpl = sub.add_parser("cpl-fix", help="Convert KiCad pos CSV with JLCPCB rotation and centroid corrections.")
    p_cpl.add_argument("pos", help="KiCad export pos CSV")
    p_cpl.add_argument("--out", required=True, help="Output JLCPCB CPL CSV")
    p_cpl.add_argument("--orientation-out", default=None, help="Optional orientation audit CSV")
    p_cpl.add_argument("--pcb", default=None, help=".kicad_pcb for centroid offset, compass orientation & unit guard")
    p_cpl.add_argument("--override", default=None, help="Custom rotation override CSV (pattern,delta_deg,source)")
    p_cpl.add_argument("--side", choices=["Top", "Bottom", "both"], default="both")
    p_cpl.set_defaults(func=cmd_cpl_fix)

    p_l = sub.add_parser("lcsc-check", help="Validate BOM LCSC codes via live API or offline mock JSON.")
    p_l.add_argument("bom", help="BOM CSV")
    p_l.add_argument("--qty", type=int, default=100, help="Target build quantity (default 100)")
    p_l.add_argument("--min-stock-mult", type=int, default=3, help="Stock safety multiplier (default 3)")
    p_l.add_argument("--allow-low-stock", action="store_true", help="Warn instead of failing rc=1 on insufficient stock")
    p_l.add_argument("--mock-json", default=None, help="Offline mock LCSC catalog JSON")
    p_l.add_argument("--out", default=None, help="JSON report output path")
    p_l.set_defaults(func=cmd_lcsc_check)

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
