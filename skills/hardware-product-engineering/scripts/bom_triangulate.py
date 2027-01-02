#!/usr/bin/env python3
"""Multi-region BOM quote triangulation, Incoterms landed-cost, staleness & channel-risk auditor.

CSV columns (case/punctuation-insensitive headers; optional columns have safe defaults):
  part, mpn, qty_per_board, supplier, region, channel, currency, unit_price, fx_to_usd,
  incoterm, shipping_usd_per_unit (alias: shipping_usd), duty_pct, stock, quote_date, in_stock
`region` accepts any user-defined country or region string (normalized; blank/'global' excluded from multi-region count).
Blank `channel` defaults to `unknown` (never assumed authorized); explicit `stock <= 0` is treated as out of stock, while blank `stock` falls back to `in_stock` and flags `UNKNOWN_STOCK`.

Uses Python 3.10+ standard library only.
Exit codes: 0 clean | 1 sourcing risk found | 2 invalid input/CSV error.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any


BUYER_FREIGHT_INCOTERMS = {"EXW", "FCA", "FAS", "FOB"}
PREPAID_FREIGHT_INCOTERMS = {"CFR", "CIF", "CPT", "CIP", "DAP", "DPU"}
VALID_INCOTERMS = BUYER_FREIGHT_INCOTERMS | PREPAID_FREIGHT_INCOTERMS | {"DDP"}
AUTH_CHANNELS = {"authorized", "direct", "oem", "ocia", "ecia", "franchise"}
UNSPECIFIED_REGIONS = {"", "global", "unspecified", "unknown", "worldwide"}


def _fail(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return 2


def _norm_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", h.strip().lower())


def _parse_bool(raw: str, default: bool = True) -> bool:
    s = raw.strip().lower()
    if not s:
        return default
    if s in {"1", "true", "yes", "y", "in_stock", "instock", "available"}:
        return True
    if s in {"0", "false", "no", "n", "oos", "out_of_stock", "backorder", "sold_out"}:
        return False
    raise ValueError(f"Invalid boolean for in_stock: {raw!r}")


def _norm_region(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")


def _parse_float(raw: str, field: str, default: float | None = None, min_val: float = 0.0, decimal_comma: bool = False) -> float:
    s = raw.strip()
    if not s:
        if default is not None:
            return default
        raise ValueError(f"Missing numeric field '{field}'.")
    if decimal_comma:
        if "," in s and "." in s:
            if s.rfind(",") > s.rfind("."):
                s = s.replace(".", "").replace(",", ".")
            else:
                s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    try:
        v = float(s)
    except ValueError as exc:
        raise ValueError(f"Invalid number for '{field}': {raw!r}") from exc
    if not math.isfinite(v) or v < min_val:
        raise ValueError(f"'{field}' must be finite and >= {min_val} (got {v!r}).")
    return v


def _parse_int(raw: str, field: str, default: int = 0) -> int:
    s = raw.strip()
    if not s:
        return default
    try:
        v = int(float(s))
    except ValueError as exc:
        raise ValueError(f"Invalid integer for '{field}': {raw!r}") from exc
    if v < 0:
        raise ValueError(f"'{field}' must be >= 0 (got {v}).")
    return v


def _landed_usd(
    unit_price: float,
    fx_to_usd: float,
    incoterm: str,
    shipping_usd_per_unit: float,
    duty_pct: float,
    duty_basis: str = "cif",
) -> float:
    base_usd = unit_price * fx_to_usd
    if incoterm == "DDP":
        return base_usd
    freight = shipping_usd_per_unit if incoterm in BUYER_FREIGHT_INCOTERMS else 0.0
    if duty_basis == "fob":
        return base_usd * (1.0 + duty_pct / 100.0) + freight
    return (base_usd + freight) * (1.0 + duty_pct / 100.0)


def _read_csv_sniff(path: Path) -> tuple[list[list[str]], str]:
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    if not lines:
        return [], ","
    sample = "\n".join(lines[:10])
    delim = ","
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        if lines[0].count(";") > lines[0].count(","):
            delim = ";"
        elif lines[0].count("\t") > lines[0].count(","):
            delim = "\t"
    return list(csv.reader(lines, delimiter=delim)), delim


def _col_map(headers: list[str]) -> dict[str, int]:
    norm = [_norm_header(h) for h in headers]
    aliases = {
        "part": ["part", "item", "name", "description", "ref"],
        "mpn": ["mpn", "partnumber", "manufacturerpartnumber", "sku"],
        "qty_per_board": ["qtyperboard", "qty", "quantity", "qpb"],
        "supplier": ["supplier", "distributor", "vendor", "source"],
        "region": ["region", "market", "country"],
        "channel": ["channel", "sourcetype", "tier", "authorized"],
        "currency": ["currency", "curr", "ccy"],
        "unit_price": ["unitprice", "price", "cost"],
        "fx_to_usd": ["fxtousd", "fx", "exchangerate"],
        "incoterm": ["incoterm", "incoterms", "terms"],
        "shipping_usd": ["shippingusdperunit", "freightusdperunit", "shippingusd", "freightusd", "shipping", "freight"],
        "duty_pct": ["dutypct", "customspct", "duty", "tariffpct"],
        "stock": ["stock", "inventory", "availableqty"],
        "quote_date": ["quotedate", "date", "retrieveddate", "asof"],
        "in_stock": ["instock", "available", "stockstatus"],
    }
    found: dict[str, int] = {}
    for key, names in aliases.items():
        for name in names:
            if name in norm:
                found[key] = norm.index(name)
                break
    return found


def audit_quotes(args: argparse.Namespace) -> tuple[dict[str, Any] | None, int]:
    if args.build_qty <= 0 or args.min_sources <= 0 or args.min_stock_mult <= 0 or args.max_age_days <= 0:
        return None, _fail("--build-qty, --min-sources, --min-stock-mult, and --max-age-days must be > 0.")
    if not math.isfinite(args.inflation_mult) or args.inflation_mult <= 1.0:
        return None, _fail("--inflation-mult must be > 1.0 and finite.")

    try:
        as_of = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
    except ValueError:
        return None, _fail(f"Invalid --as-of date (expected YYYY-MM-DD): {args.as_of!r}")

    csv_path = Path(args.csv)
    if not csv_path.is_file():
        return None, _fail(f"Quote CSV not found: {csv_path}")

    try:
        rows, delim = _read_csv_sniff(csv_path)
    except (OSError, UnicodeDecodeError) as exc:
        return None, _fail(f"Cannot read CSV: {exc}")
    use_dec_comma = bool(args.decimal_comma or delim == ";")

    if len(rows) < 2:
        return None, _fail("CSV must contain a header row and at least one quote row.")

    cmap = _col_map(rows[0])
    required = ["mpn", "supplier", "unit_price"]
    missing = [c for c in required if c not in cmap]
    if missing:
        return None, _fail(f"CSV missing required column(s): {', '.join(missing)}. Headers: {rows[0]}")

    parts: dict[str, dict[str, Any]] = {}
    for rno, row in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in row):
            continue

        def _get(col: str, default: str = "") -> str:
            idx = cmap.get(col)
            return row[idx].strip() if (idx is not None and idx < len(row)) else default

        try:
            mpn = _get("mpn")
            supplier = _get("supplier")
            if not mpn or not supplier:
                raise ValueError("Empty mpn or supplier.")
            part_label = _get("part") or mpn
            raw_qpb = _get("qty_per_board")
            qpb = _parse_int(raw_qpb, "qty_per_board", default=1)
            if qpb <= 0:
                raise ValueError("qty_per_board must be > 0.")
            region = _norm_region(_get("region"))
            channel = (_get("channel") or "unknown").lower()
            currency = (_get("currency") or "USD").upper()
            unit_price = _parse_float(_get("unit_price"), "unit_price", min_val=0.0, decimal_comma=use_dec_comma)
            fx_default = 1.0 if currency == "USD" else None
            fx_to_usd = _parse_float(_get("fx_to_usd"), "fx_to_usd", default=fx_default, min_val=0.000001, decimal_comma=use_dec_comma)
            incoterm = (_get("incoterm") or "EXW").upper()
            if incoterm not in VALID_INCOTERMS:
                raise ValueError(f"Unsupported incoterm '{incoterm}'. Valid: {', '.join(sorted(VALID_INCOTERMS))}")
            shipping_usd = _parse_float(_get("shipping_usd"), "shipping_usd_per_unit", default=0.0, min_val=0.0, decimal_comma=use_dec_comma)
            duty_pct = _parse_float(_get("duty_pct"), "duty_pct", default=0.0, min_val=0.0, decimal_comma=use_dec_comma)
            raw_stock = _get("stock")
            stock: int | None = _parse_int(raw_stock, "stock") if raw_stock else None
            raw_in_stock = _get("in_stock")
            in_stock = _parse_bool(raw_in_stock, default=True) and (stock is None or stock > 0)
            qdate_raw = _get("quote_date")
            qdate: dt.date | None = None
            if qdate_raw:
                qdate = dt.date.fromisoformat(qdate_raw)
            landed = _landed_usd(unit_price, fx_to_usd, incoterm, shipping_usd, duty_pct, duty_basis=args.duty_basis)
        except ValueError as exc:
            return None, _fail(f"Row {rno}: {exc}")

        key = mpn.upper()
        p = parts.setdefault(key, {"part": part_label, "mpn": mpn, "qty_per_board": qpb, "explicit_qtys": set(), "quotes": []})
        p["qty_per_board"] = max(p["qty_per_board"], qpb)
        if raw_qpb != "":
            p["explicit_qtys"].add(qpb)
        p["quotes"].append({
            "supplier": supplier,
            "region": region,
            "channel": channel,
            "is_authorized": channel in AUTH_CHANNELS,
            "currency": currency,
            "unit_price": unit_price,
            "fx_to_usd": fx_to_usd,
            "incoterm": incoterm,
            "shipping_usd": shipping_usd,
            "duty_pct": duty_pct,
            "landed_usd": round(landed, 4),
            "stock": stock,
            "in_stock": in_stock,
            "quote_date": qdate.isoformat() if qdate else "",
            "age_days": (as_of - qdate).days if qdate else None,
        })

    if not parts:
        return None, _fail("No quote rows parsed from CSV.")

    items: list[dict[str, Any]] = []
    risk_count = 0
    total_best_usd = 0.0
    total_auth_usd = 0.0
    missing_auth_total = False

    for p in parts.values():
        qpb = p["qty_per_board"]
        need_stock = args.build_qty * qpb * args.min_stock_mult
        quotes = p["quotes"]
        live = [q for q in quotes if q["in_stock"]]
        ghost_count = len(quotes) - len(live)
        live_suppliers = sorted({q["supplier"].lower() for q in live})
        live_regions = sorted({q["region"] for q in live if q["region"] not in UNSPECIFIED_REGIONS})
        auth_live = [q for q in live if q["is_authorized"]]

        flags: list[str] = []
        if len(p["explicit_qtys"]) > 1:
            vals = ",".join(str(x) for x in sorted(p["explicit_qtys"]))
            flags.append(f"QTY_MISMATCH({vals}: using max; too low if rows are separate BOM lines)")
        if not live:
            flags.append("NO_IN_STOCK_QUOTES")
        else:
            if len(live_suppliers) < args.min_sources:
                flags.append(f"LOW_SOURCES({len(live_suppliers)}<{args.min_sources})")
            if args.require_multi_region and len(live_regions) < 2:
                flags.append("SINGLE_REGION")
            if not auth_live:
                flags.append("NO_AUTHORIZED_CHANNEL")
            known_stocks = [q["stock"] for q in (auth_live if auth_live else live) if q["stock"] is not None]
            if not known_stocks:
                flags.append("UNKNOWN_STOCK")
            else:
                total_stock = sum(known_stocks)
                if total_stock < need_stock:
                    flags.append(f"LOW_STOCK({total_stock}<{need_stock})")

            # Stale quotes
            stale = [q["supplier"] for q in live if q["age_days"] is None or q["age_days"] > args.max_age_days or q["age_days"] < 0]
            if stale:
                missing_or_old = "MISSING_OR_STALE_DATE"
                flags.append(f"{missing_or_old}({','.join(stale[:3])})")

            # Catalog inflation (> inflation_mult * median live landed cost)
            med = statistics.median(q["landed_usd"] for q in live)
            if med > 0:
                inflated = [q["supplier"] for q in live if q["landed_usd"] > med * args.inflation_mult]
                if inflated:
                    flags.append(f"INFLATED_QUOTE({','.join(inflated[:3])})")
            else:
                med = 0.0

        best_live = min((q["landed_usd"] for q in live), default=None)
        best_auth = min((q["landed_usd"] for q in auth_live), default=None)
        if best_live is not None:
            total_best_usd += best_live * qpb
        if best_auth is not None:
            total_auth_usd += best_auth * qpb
        else:
            missing_auth_total = True

        if flags:
            risk_count += 1

        items.append({
            "part": p["part"],
            "mpn": p["mpn"],
            "qty_per_board": qpb,
            "need_stock": need_stock,
            "live_sources": len(live_suppliers),
            "live_regions": live_regions,
            "ghost_quotes_excluded": ghost_count,
            "best_landed_usd": round(best_live, 4) if best_live is not None else None,
            "best_auth_landed_usd": round(best_auth, 4) if best_auth is not None else None,
            "line_best_usd": round(best_live * qpb, 4) if best_live is not None else 0.0,
            "line_auth_usd": round(best_auth * qpb, 4) if best_auth is not None else None,
            "flags": flags,
        })

    # Pareto share
    for it in items:
        it["pareto_pct"] = round((it["line_best_usd"] / total_best_usd) * 100.0, 1) if total_best_usd > 0 else 0.0
    items.sort(key=lambda x: -x["line_best_usd"])

    regions_covered = sorted({r for it in items for r in it["live_regions"]})
    report = {
        "as_of": as_of.isoformat(),
        "build_qty": args.build_qty,
        "min_sources": args.min_sources,
        "min_stock_mult": args.min_stock_mult,
        "max_age_days": args.max_age_days,
        "regions_covered": regions_covered,
        "parts_total": len(items),
        "parts_with_risk": risk_count,
        "total_best_landed_usd": round(total_best_usd, 4),
        "total_auth_landed_usd": round(total_auth_usd, 4) if not missing_auth_total else None,
        "items": items,
    }
    return report, (1 if risk_count else 0)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("csv", help="Multi-region quote CSV path")
    ap.add_argument("--build-qty", type=int, default=100, help="Target build quantity (default: 100)")
    ap.add_argument("--min-sources", type=int, default=2, help="Minimum distinct in-stock suppliers (default: 2)")
    ap.add_argument("--min-stock-mult", type=int, default=3, help="Stock safety multiplier vs build demand (default: 3)")
    ap.add_argument("--max-age-days", type=int, default=30, help="Maximum quote age in days (default: 30)")
    ap.add_argument("--inflation-mult", type=float, default=2.0, help="Flag quotes > X times median landed cost (default: 2.0)")
    ap.add_argument("--require-multi-region", action="store_true", help="Flag parts available in fewer than 2 distinct user-defined regions/countries")
    ap.add_argument("--duty-basis", choices=["cif", "fob"], default="cif", help="Customs valuation basis: cif (goods+freight) or fob (goods only, e.g., US 19 U.S.C. 1401a)")
    ap.add_argument("--decimal-comma", action="store_true", help="Parse decimal commas (also enabled automatically for semicolon CSVs)")
    ap.add_argument("--as-of", default=None, help="Reference date YYYY-MM-DD (default: today)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args()
    report, rc = audit_quotes(args)
    if report is None:
        return rc
    if args.json:
        print(json.dumps(report, indent=2))
        return rc

    auth_str = f"${report['total_auth_landed_usd']:.2f}" if report["total_auth_landed_usd"] is not None else "INCOMPLETE (missing authorized quote)"
    print(
        f"BOM TRIANGULATION (as of {report['as_of']} | qty={report['build_qty']} | "
        f"min_sources={report['min_sources']} | max_age={report['max_age_days']}d)"
    )
    print(f"  Board Landed BOM -> Best-Overall: ${report['total_best_landed_usd']:.2f} | Authorized-Only: {auth_str}")
    print(f"  Regions covered: {', '.join(report['regions_covered']) or 'none'}")
    print(f"  Parts: {report['parts_total']} total | {report['parts_with_risk']} flagged")
    print(f"{'MPN':<24} {'Qty':>4} {'Best$':>8} {'Auth$':>8} {'Share':>6} {'Src':>3} {'Regions':<18} {'Flags'}")
    for it in report["items"]:
        best_s = f"{it['best_landed_usd']:.3f}" if it["best_landed_usd"] is not None else "N/A"
        auth_s = f"{it['best_auth_landed_usd']:.3f}" if it["best_auth_landed_usd"] is not None else "N/A"
        regs = ",".join(it["live_regions"])[:18] or "-"
        fl = "; ".join(it["flags"]) or "OK"
        print(f"{it['mpn'][:24]:<24} {it['qty_per_board']:>4} {best_s:>8} {auth_s:>8} {it['pareto_pct']:>5.1f}% {it['live_sources']:>3} {regs:<18} {fl}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
