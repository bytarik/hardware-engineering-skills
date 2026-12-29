#!/usr/bin/env python3
"""Currency-agnostic hardware unit economics, margin, distributor discount & break-even calculator.

Uses Python 3.10+ standard library only.
Exit codes: 0 ok | 2 invalid input.
"""
from __future__ import annotations

import argparse
import json
import math
import sys


def _fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(2)


def _pos(v: float, name: str) -> None:
    if not math.isfinite(v) or v <= 0.0:
        _fail(f"{name} must be > 0 and finite (got: {v!r}).")


def _nonneg(v: float, name: str) -> None:
    if not math.isfinite(v) or v < 0.0:
        _fail(f"{name} must be >= 0 and finite (got: {v!r}).")


def _pct(v: float, name: str, max_pct: float = 100.0) -> None:
    if not math.isfinite(v) or v < 0.0 or v >= max_pct:
        _fail(f"{name} must be in [0, {max_pct}) (got: {v!r}).")


def calc_row(
    qty: int,
    bom_usd: float,
    pcb_usd: float,
    pcba_usd: float,
    enclosure_usd: float,
    customs_pct: float,
    shipping_usd: float,
    fx_rate: float,
    sale_price: float,
    vat_pct: float,
    dealer_pct: float,
    fixed_cost: float,
    commission_pct: float = 0.0,
    commission_on_gross: bool = False,
    outbound_ship: float = 0.0,
    return_pct: float = 0.0,
    cloud_total: float = 0.0,
    fx_shock_pct: float = 0.0,
    duty_basis: str = "cif",
) -> dict[str, float | int | None]:
    # pcb_usd/pcba_usd/shipping_usd are per-unit; fixed_cost & cloud_total amortize across qty.
    exworks_usd = bom_usd + pcb_usd + pcba_usd + enclosure_usd
    if duty_basis == "fob":
        landed_usd = exworks_usd * (1.0 + customs_pct / 100.0) + shipping_usd
    else:
        landed_usd = (exworks_usd + shipping_usd) * (1.0 + customs_pct / 100.0)
    landed_local = landed_usd * fx_rate

    net_sale = sale_price / (1.0 + vat_pct / 100.0)
    gross_profit = net_sale - landed_local
    gross_pct = (gross_profit / net_sale) * 100.0

    dealer_net = net_sale * (1.0 - dealer_pct / 100.0)
    dealer_profit = dealer_net - landed_local
    dealer_margin_pct = (dealer_profit / dealer_net) * 100.0

    comm_base = sale_price if commission_on_gross else net_sale
    commission_fee = comm_base * (commission_pct / 100.0)
    return_reserve = net_sale * (return_pct / 100.0)
    cloud_per_unit = cloud_total / qty
    net_contribution = gross_profit - commission_fee - outbound_ship - return_reserve - cloud_per_unit
    net_contrib_pct = (net_contribution / net_sale) * 100.0

    be_direct = math.ceil(fixed_cost / gross_profit) if (fixed_cost > 0 and gross_profit > 0) else (0 if fixed_cost == 0 else None)
    be_dealer = math.ceil(fixed_cost / dealer_profit) if (fixed_cost > 0 and dealer_profit > 0) else (0 if fixed_cost == 0 else None)
    be_net_direct = math.ceil((fixed_cost + cloud_total) / (gross_profit - commission_fee - outbound_ship - return_reserve)) if (
        (fixed_cost + cloud_total) > 0 and (gross_profit - commission_fee - outbound_ship - return_reserve) > 0
    ) else (0 if (fixed_cost + cloud_total) == 0 else None)
    unit_with_fixed = landed_local + (fixed_cost / qty)

    row: dict[str, float | int | None] = {
        "qty": qty,
        "exworks_usd": round(exworks_usd, 2),
        "landed_cost": round(landed_local, 2),
        "unit_with_fixed": round(unit_with_fixed, 2),
        "net_sale": round(net_sale, 2),
        "gross_profit": round(gross_profit, 2),
        "gross_pct": round(gross_pct, 1),
        "dealer_net": round(dealer_net, 2),
        "dealer_profit": round(dealer_profit, 2),
        "dealer_margin_pct": round(dealer_margin_pct, 1),
        "be_direct": be_direct,
        "be_dealer": be_dealer,
        "net_contribution": round(net_contribution, 2),
        "net_contrib_pct": round(net_contrib_pct, 1),
        "be_net_direct": be_net_direct,
    }
    if fx_shock_pct > 0.0:
        shocked_landed = landed_local * (1.0 + fx_shock_pct / 100.0)
        row["fx_shock_contrib"] = round(net_contribution - (shocked_landed - landed_local), 2)
    return row


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bom-usd", type=float, required=True, help="Per-unit component BOM cost (USD)")
    ap.add_argument("--pcb-usd", type=float, default=0.0, help="Per-unit bare PCB cost (USD)")
    ap.add_argument("--pcba-usd", type=float, default=0.0, help="Per-unit assembly/PCBA cost (USD)")
    ap.add_argument("--enclosure-usd", type=float, default=0.0, help="Per-unit enclosure/adapter/cable cost (USD)")
    ap.add_argument("--customs-pct", type=float, default=0.0, help="Customs/duty/clearance percentage (%%)")
    ap.add_argument("--duty-basis", choices=["cif", "fob"], default="cif", help="Duty basis: cif (goods+freight) or fob (goods only, e.g., US)")
    ap.add_argument("--shipping-usd", type=float, default=0.0, help="Per-unit freight/shipping cost (USD)")
    ap.add_argument("--currency", default="USD", help="Target selling currency code (default: USD)")
    ap.add_argument("--fx-rate", type=float, default=1.0, help="Exchange rate: local currency per 1 USD (default: 1.0)")
    ap.add_argument("--sale-price", type=float, required=True, help="Retail selling price in --currency (tax-inclusive if --vat-pct > 0)")
    ap.add_argument("--vat-pct", type=float, default=0.0, help="VAT / sales tax included in --sale-price (%%, default: 0; pass e.g. 20 for VAT-inclusive markets)")
    ap.add_argument("--dealer-pct", type=float, default=25.0, help="Distributor/dealer discount (%%, default: 25)")
    ap.add_argument("--fixed-cost", type=float, default=0.0, help="Fixed NRE/EMC/tooling cost (in --currency)")
    ap.add_argument("--qty", default="100", help="Quantity or comma-separated list (e.g. 5,20,100,500)")
    ap.add_argument("--min-gross-pct", type=float, default=35.0, help="Minimum target gross margin (%%, default: 35)")
    ap.add_argument("--commission-pct", type=float, default=0.0, help="Payment/marketplace commission (%%, default: 0)")
    ap.add_argument("--commission-on-gross", action="store_true", help="Apply commission to tax-inclusive sale price")
    ap.add_argument("--outbound-ship", type=float, default=0.0, help="Outbound shipping/fulfillment per unit in --currency")
    ap.add_argument("--return-pct", type=float, default=0.0, help="Withdrawal/RMA return reserve as %% of net sale")
    ap.add_argument("--cloud-total", type=float, default=0.0, help="Total multi-year cloud/server cost in --currency amortized over qty")
    ap.add_argument("--fx-shock-pct", type=float, default=0.0, help="Adverse FX shock %% stress test (e.g. 15)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    a = build_parser().parse_args()
    _nonneg(a.bom_usd, "--bom-usd")
    _nonneg(a.pcb_usd, "--pcb-usd")
    _nonneg(a.pcba_usd, "--pcba-usd")
    _nonneg(a.enclosure_usd, "--enclosure-usd")
    _nonneg(a.shipping_usd, "--shipping-usd")
    _nonneg(a.customs_pct, "--customs-pct")
    _nonneg(a.fixed_cost, "--fixed-cost")
    _pos(a.fx_rate, "--fx-rate")
    _pos(a.sale_price, "--sale-price")
    _pct(a.vat_pct, "--vat-pct", 100.0)
    _pct(a.dealer_pct, "--dealer-pct", 100.0)
    _pct(a.min_gross_pct, "--min-gross-pct", 100.0)
    _pct(a.commission_pct, "--commission-pct", 100.0)
    _nonneg(a.outbound_ship, "--outbound-ship")
    _pct(a.return_pct, "--return-pct", 100.0)
    _nonneg(a.cloud_total, "--cloud-total")
    _nonneg(a.fx_shock_pct, "--fx-shock-pct")

    qtys: list[int] = []
    for tok in str(a.qty).split(","):
        s = tok.strip()
        if not s:
            continue
        try:
            q = int(s)
        except ValueError:
            _fail(f"Invalid --qty value: {s!r}")
        if q <= 0:
            _fail(f"--qty must be > 0: {q}")
        qtys.append(q)
    if not qtys:
        _fail("Provide at least one --qty value.")

    cur = str(a.currency).strip().upper() or "USD"
    rows = [
        calc_row(
            q, a.bom_usd, a.pcb_usd, a.pcba_usd, a.enclosure_usd,
            a.customs_pct, a.shipping_usd, a.fx_rate, a.sale_price,
            a.vat_pct, a.dealer_pct, a.fixed_cost,
            commission_pct=a.commission_pct,
            commission_on_gross=a.commission_on_gross,
            outbound_ship=a.outbound_ship,
            return_pct=a.return_pct,
            cloud_total=a.cloud_total,
            fx_shock_pct=a.fx_shock_pct,
            duty_basis=a.duty_basis,
        )
        for q in qtys
    ]

    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    show_net = any([a.commission_pct > 0, a.outbound_ship > 0, a.return_pct > 0, a.cloud_total > 0, a.fx_shock_pct > 0])
    tax_note = " (pass --vat-pct for VAT-inclusive markets)" if a.vat_pct == 0.0 else ""
    print(
        f"Unit Economics | Sale={a.sale_price:.2f} {cur} (tax {a.vat_pct:g}%{tax_note}) | "
        f"Duty={a.duty_basis.upper()} | Net={rows[0]['net_sale']:.2f} {cur} | "
        f"FX={a.fx_rate:g} {cur}/USD | Fixed={a.fixed_cost:,.0f} {cur}"
    )
    print(f"{'Qty':>6} {'ExW $':>8} {'Landed':>10} {'Amort':>10} {'Gross':>10} {'Gross %':>8} {'Deal %':>8} {'BE Dir':>7} {'BE Deal':>8} {'Status':>8}")
    for r in rows:
        be_d = str(r["be_direct"]) if r["be_direct"] is not None else "NONE"
        be_b = str(r["be_dealer"]) if r["be_dealer"] is not None else "NONE"
        if show_net and float(r["net_contribution"]) <= 0:
            flag = "LOSS"
        else:
            flag = "OK" if float(r["gross_pct"]) >= a.min_gross_pct else "LOW"
        print(
            f"{r['qty']:>6} {r['exworks_usd']:>8.2f} {r['landed_cost']:>10.2f} "
            f"{r['unit_with_fixed']:>10.2f} {r['gross_profit']:>10.2f} {r['gross_pct']:>7.1f}% "
            f"{r['dealer_margin_pct']:>7.1f}% {be_d:>7} {be_b:>8} {flag:>8}"
        )
        if show_net:
            shock_txt = f" | FX+{a.fx_shock_pct:g}%={r['fx_shock_contrib']:.2f}" if "fx_shock_contrib" in r else ""
            be_net = str(r["be_net_direct"]) if r["be_net_direct"] is not None else "NONE"
            print(f"       -> Net Contrib: {r['net_contribution']:.2f} {cur} ({r['net_contrib_pct']:.1f}%) | BE NetDir: {be_net}{shock_txt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
