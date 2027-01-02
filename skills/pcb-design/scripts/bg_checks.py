#!/usr/bin/env python3
"""Electrical/physical verification checks C2..C6 for board_graph.py (stdlib only, EXPERIMENTAL).

Imported by board_graph.py. Each check operates on a BoardGraph instance and returns a CheckSummary.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from netlist_rules import (
    Netlist,
    Uncheckable,
    check_channels,
    check_fets,
    check_i2c,
    check_power_parts,
    check_single_pins,
    check_supply_pins,
    check_usb,
    is_ground,
    ohms,
    short,
)

if TYPE_CHECKING:
    from board_graph import BoardGraph, CheckSummary, ComponentNode, Finding, PinData


# ---------------------------------------------------------------------------
# Helpers shared across checks
# ---------------------------------------------------------------------------

def _pin_spec_for(cn: ComponentNode, pd: PinData) -> dict[str, Any]:
    """Match pin_specs by exact pin number, exact pinfunction, or regex on pinfunction."""
    if pd.pin in cn.pin_specs:
        return cn.pin_specs[pd.pin]
    if pd.fn and pd.fn in cn.pin_specs:
        return cn.pin_specs[pd.fn]
    if pd.fn:
        for pat, spec in cn.pin_specs.items():
            if re.fullmatch(pat, pd.fn, re.I):
                return spec
    return {}


def _logic_thresholds(g: BoardGraph, spec: Any) -> dict[str, Any] | None:
    if spec is None:
        return None
    if isinstance(spec, str):
        fam = g.logic_families.get(spec)
        if fam is None:
            raise Uncheckable(f"unknown logic family {spec!r}")
        return fam
    if isinstance(spec, dict):
        return spec
    return None


def _net_voltage_envelope(g: BoardGraph, net_name: str, off_domains: set[str] | None = None) -> tuple[float, float] | None:
    """Best-known voltage envelope [v_min, v_max] of a net under normal or partial-power states."""
    if net_name not in g.nets:
        return None
    nn = g.nets[net_name]
    if nn.is_gnd:
        return (0.0, 0.0)
    if off_domains and nn.powered_when in off_domains:
        return (0.0, 0.0)
    return nn.v_range


def _net_drivers_voltage(
    g: BoardGraph,
    net_name: str,
    exclude_pin: tuple[str, str],
    off_domains: set[str] | None = None,
) -> list[tuple[float, float, str | None, float]]:
    """Voltage envelopes [(v_lo, v_hi, source_domain_net, r_source_ohm)] driven onto net_name by OTHER sources."""
    if net_name not in g.nets:
        return []
    nn = g.nets[net_name]
    if nn.is_gnd:
        return [(0.0, 0.0, None, 0.0)]
    if off_domains and nn.powered_when in off_domains:
        return [(0.0, 0.0, None, 0.0)]
    out: list[tuple[float, float, str | None, float]] = []
    if nn.v_range is not None:
        out.append((nn.v_range[0], nn.v_range[1], net_name, 0.0))
    for t in nn.terminals:
        if (t.ref, t.pin) == exclude_pin:
            continue
        ps = _pin_spec_for(g.nodes[t.ref], t)
        role = ps.get("role", "")
        if role not in ("cmos_out", "cmos_io", "open_drain", "analog_out", "power_out"):
            continue
        r_src = float(ps.get("r_source_ohm") or 0.0)
        dom = ps.get("domain")
        if dom:
            try:
                dnet = g.resolve_net(str(dom))
                dv = _net_voltage_envelope(g, dnet, off_domains)
                if dv is not None:
                    out.append((0.0, dv[1], dnet, r_src))
            except Uncheckable:
                pass
        else:
            fam = _logic_thresholds(g, ps.get("logic")) if ps.get("logic") else None
            if fam and fam.get("vdd") is not None:
                out.append((0.0, float(fam["vdd"]), None, r_src))
    return out


def _trace_series_paths(g: BoardGraph, start_net: str, max_hops: int = 2) -> list[tuple[str, float]]:
    """Find nets reachable from start_net through 0..max_hops series resistors: [(net, total_r_ohm)]."""
    best: dict[str, float] = {start_net: 0.0}
    frontier: list[tuple[str, float, int]] = [(start_net, 0.0, 0)]
    while frontier:
        cur, r_acc, hops = frontier.pop(0)
        if hops >= max_hops:
            continue
        for t in g.nets[cur].terminals:
            cn = g.nodes[t.ref]
            if not cn.is_a("R") or len(cn.pins) != 2:
                continue
            rv = ohms(cn.value)
            if rv is None or rv < 0:
                continue
            for nxt in cn.other_nets(cur):
                if is_ground(nxt):
                    continue
                cand = r_acc + rv
                if cand < best.get(nxt, math.inf):
                    best[nxt] = cand
                    frontier.append((nxt, cand, hops + 1))
    return list(best.items())


# ---------------------------------------------------------------------------
# C2: Topology, Pin Direction, Logic Margins, Back-Feed & Block Port Contracts
# ---------------------------------------------------------------------------

def check_c2_interface(g: BoardGraph, target_block: str | None = None) -> CheckSummary:
    from board_graph import Finding, _summarize

    findings: list[Finding] = []
    scope = target_block or "board"
    add = lambda lv, sc, rule, txt: findings.append(Finding("c2_interface", lv, sc, rule, txt))

    selected = [b for b in g.blocks if target_block is None or b["name"] == target_block]
    allowed_refs: set[str] | None = None
    allowed_nets: set[str] | None = None
    if target_block is not None:
        allowed_refs = set()
        allowed_nets = set()
        for b in selected:
            allowed_refs |= g.block_members(b)
            for side in ("in", "out"):
                if b.get(side):
                    try:
                        allowed_nets.add(g.resolve_net(str(b[side])))
                    except Uncheckable:
                        pass
            for port in b.get("ports") or []:
                if isinstance(port, dict) and port.get("net"):
                    try:
                        allowed_nets.add(g.resolve_net(str(port["net"])))
                    except Uncheckable:
                        pass
        for r in list(allowed_refs):
            if r in g.nodes:
                allowed_nets |= {p.net for p in g.nodes[r].pins.values()}

    # 1. Reuse schematic heuristic rules from netlist_rules.py (supply pins, FETs, I2C, USB-C, bootstrap, channels)
    try:
        nl = Netlist(str(g.netlist_path))
        rails_map = {re.escape(nn.short_name): list(nn.v_range) for nn in g.nets.values() if nn.v_range is not None}
        raw_hits = [
            *check_supply_pins(nl),
            *check_single_pins(nl),
            *check_fets(nl),
            *check_i2c(nl, []),
            *check_usb(nl),
            *check_power_parts(nl, rails_map),
            *check_channels(nl),
        ]
        for lv, rule, ref, txt in sorted(set(raw_hits)):
            if allowed_refs is not None and ref not in allowed_refs and ref not in {short(n) for n in (allowed_nets or set())}:
                continue
            add(lv, scope, f"sch-{rule}", f"{ref}: {txt}")
    except Uncheckable as exc:
        add("UNCHECKABLE", "board", "sch-rules", str(exc))

    # 2. Pin-level direction conflicts (multi-driver push-pull contention) & undriven inputs
    checked_pins = 0
    for nname, nn in sorted(g.nets.items()):
        if allowed_nets is not None and nname not in allowed_nets:
            continue
        if nn.is_gnd or nname.lower().startswith("unconnected"):
            continue
        push_pull_drivers: list[str] = []
        any_drivers: list[str] = []
        strict_inputs: list[str] = []
        has_passive = False
        for t in nn.terminals:
            cn = g.nodes[t.ref]
            ps = _pin_spec_for(cn, t)
            role = ps.get("role", "")
            if ps:
                checked_pins += 1
            if cn.is_a("R") or cn.is_a("L") or cn.is_a("F") or cn.is_a("FB") or cn.is_a("J") or cn.is_a("SW"):
                has_passive = True
            # Determine driver vs input from explicit pin_spec first, then KiCad pintype
            if role in ("cmos_out", "analog_out", "gate_drv", "power_out"):
                push_pull_drivers.append(f"{t.ref}.{t.pin}({t.fn or role})")
                any_drivers.append(f"{t.ref}.{t.pin}")
            elif role in ("open_drain", "cmos_io"):
                any_drivers.append(f"{t.ref}.{t.pin}")
            elif role in ("cmos_in", "analog_in", "en"):
                strict_inputs.append(f"{t.ref}.{t.pin}({t.fn or role})")
            elif not role:
                kt = t.kicad_type.lower()
                if kt in ("output", "power_out"):
                    push_pull_drivers.append(f"{t.ref}.{t.pin}({t.fn or kt})")
                    any_drivers.append(f"{t.ref}.{t.pin}")
                elif kt in ("bidirectional", "open_collector", "open_emitter", "tri_state"):
                    any_drivers.append(f"{t.ref}.{t.pin}")
                elif kt == "input":
                    strict_inputs.append(f"{t.ref}.{t.pin}({t.fn or kt})")

        if len(push_pull_drivers) >= 2:
            # Two power_out pins of the same IC (parallel pins) are fine; distinct refs are a conflict
            distinct_refs = {d.split(".")[0] for d in push_pull_drivers}
            if len(distinct_refs) >= 2:
                add("VIOLATION", scope, "multi-driver",
                    f"net {nn.short_name} has {len(distinct_refs)} push-pull drivers: {', '.join(push_pull_drivers[:4])}")
        if strict_inputs and not any_drivers and not has_passive and not nn.is_supply and nn.v_range is None:
            add("VIOLATION", scope, "undriven-input",
                f"net {nn.short_name} feeds input(s) {', '.join(strict_inputs[:4])} with no driver, pull resistor, or supply")

    # 3. Logic threshold margins & Pin absolute-max / ESD clamp / Back-feed (including powered-off rails!)
    power_states: set[str] = {nn.powered_when for nn in g.nets.values() if nn.powered_when}
    # Scenarios: normal (nothing off), plus each non-"always" power state turned off individually
    scenarios: list[tuple[str, set[str]]] = [("normal", set())]
    for pw in sorted(power_states):
        if pw != "always":
            scenarios.append((f"{pw}=OFF", {pw}))

    logic_pairs_checked = 0
    backfeed_pins_checked = 0
    seen_pin_issues: set[tuple[str, str, str]] = set()

    for nname, nn in sorted(g.nets.items()):
        if allowed_nets is not None and nname not in allowed_nets:
            continue
        if nn.is_gnd or nname.lower().startswith("unconnected"):
            continue

        # Collect all pins on this net that have explicit pin_specs (receivers / clamped pins)
        for t_rx in nn.terminals:
            cn_rx = g.nodes[t_rx.ref]
            ps_rx = _pin_spec_for(cn_rx, t_rx)
            if not ps_rx:
                continue
            rx_role = ps_rx.get("role", "")
            rx_fam = None
            try:
                rx_fam = _logic_thresholds(g, ps_rx.get("logic"))
            except Uncheckable as exc:
                add("UNCHECKABLE", scope, "logic-family", f"{t_rx.ref}.{t_rx.pin}: {exc}")
                continue

            # Reach driving nets (same net with R=0, or across series resistors up to 2 hops)
            reachable = _trace_series_paths(g, nname, max_hops=2)

            # 3a) Logic threshold margin checks (driver -> receiver)
            if rx_fam and rx_role in ("cmos_in", "cmos_io", "open_drain", "en"):
                vih = rx_fam.get("vih_min")
                vil = rx_fam.get("vil_max")
                for drv_net, r_ser in reachable:
                    for t_tx in g.nets[drv_net].terminals:
                        if t_tx.ref == t_rx.ref and t_tx.pin == t_rx.pin:
                            continue
                        ps_tx = _pin_spec_for(g.nodes[t_tx.ref], t_tx)
                        tx_role = ps_tx.get("role", "")
                        if tx_role not in ("cmos_out", "cmos_io", "open_drain"):
                            continue
                        try:
                            tx_fam = _logic_thresholds(g, ps_tx.get("logic"))
                        except Uncheckable as exc:
                            add("UNCHECKABLE", scope, "logic-family", f"{t_tx.ref}.{t_tx.pin}: {exc}")
                            continue
                        if not tx_fam:
                            continue
                        logic_pairs_checked += 1
                        voh = tx_fam.get("voh_min")
                        vol = tx_fam.get("vol_max")
                        # Open-drain HIGH comes from the pull-up rail, not tx_fam.voh_min
                        if tx_role == "open_drain" or tx_fam.get("open_drain"):
                            # Find pull-up rail on drv_net or nname
                            pu_rails = [
                                x for r_net in {drv_net, nname}
                                for term in g.nets[r_net].terminals
                                if g.nodes[term.ref].is_a("R") and len(g.nodes[term.ref].pins) == 2
                                for x in g.nodes[term.ref].other_nets(r_net)
                                if not is_ground(x) and _net_voltage_envelope(g, x) is not None
                            ]
                            if pu_rails:
                                voh = min(_net_voltage_envelope(g, x)[0] for x in pu_rails)
                        if voh is not None and vih is not None:
                            margin_h = float(voh) - float(vih)
                            if margin_h < 0:
                                add("VIOLATION", scope, "logic-high-margin",
                                    f"{t_tx.ref}.{t_tx.pin} (V_OH>={voh:g} V) -> {t_rx.ref}.{t_rx.pin} (V_IH>={vih:g} V) on {nn.short_name}: HIGH margin {margin_h:+.2f} V")
                            elif margin_h < 0.2:
                                add("REVIEW", scope, "logic-tight-margin",
                                    f"{t_tx.ref}.{t_tx.pin} -> {t_rx.ref}.{t_rx.pin} on {nn.short_name}: tight HIGH margin {margin_h:+.2f} V")
                        if vol is not None and vil is not None:
                            margin_l = float(vil) - float(vol)
                            if margin_l < 0:
                                add("VIOLATION", scope, "logic-low-margin",
                                    f"{t_tx.ref}.{t_tx.pin} (V_OL<={vol:g} V) -> {t_rx.ref}.{t_rx.pin} (V_IL<={vil:g} V) on {nn.short_name}: LOW margin {margin_l:+.2f} V")
                            elif margin_l < 0.2:
                                add("REVIEW", scope, "logic-tight-margin",
                                    f"{t_tx.ref}.{t_tx.pin} -> {t_rx.ref}.{t_rx.pin} on {nn.short_name}: tight LOW margin {margin_l:+.2f} V")

            # 3b) Signal integrity: RC rise-time check across series resistors or open-drain pull-ups
            max_rise_ns = ps_rx.get("max_rise_ns")
            if max_rise_ns is not None:
                c_in_pf = float(ps_rx.get("c_in_pf") or 10.0)
                raw_net_cfg = (g.spec.get("nets") or {}).get(nn.short_name) or (g.spec.get("nets") or {}).get(nname)
                c_bus_pf = float(raw_net_cfg.get("c_bus_pf", 10.0)) if isinstance(raw_net_cfg, dict) else 10.0
                from board_graph import parse_si
                c_shunt_pf = 0.0
                for term in nn.terminals:
                    cn_c = g.nodes[term.ref]
                    if cn_c.is_a("C") and len(cn_c.pins) == 2 and any(is_ground(x) for x in cn_c.other_nets(nname)):
                        if cv := parse_si(cn_c.value, "F"):
                            c_shunt_pf += cv * 1e12
                c_tot_f = (c_in_pf + c_bus_pf + c_shunt_pf) * 1e-12
                if rx_role == "open_drain" or (rx_fam and rx_fam.get("open_drain")):
                    pu_vals = [
                        v for term in nn.terminals
                        if g.nodes[term.ref].is_a("R") and len(g.nodes[term.ref].pins) == 2
                        for x in g.nodes[term.ref].other_nets(nname)
                        if not is_ground(x) and _net_voltage_envelope(g, x) is not None
                        and (v := ohms(g.nodes[term.ref].value)) is not None and v > 0
                    ]
                    if pu_vals:
                        r_pu = 1.0 / sum(1.0 / v for v in pu_vals)
                        tr_ns = 0.8473 * r_pu * c_tot_f * 1e9
                        if tr_ns > float(max_rise_ns):
                            add("VIOLATION", scope, "rc-rise-time",
                                f"{t_rx.ref}.{t_rx.pin} on {nn.short_name}: open-drain rise time {tr_ns:.0f} ns (R_pu={r_pu:.0f} ohm, C={c_tot_f * 1e12:.0f} pF) > {float(max_rise_ns):g} ns")
                else:
                    r_paths = [
                        r + float(_pin_spec_for(g.nodes[tm.ref], tm).get("r_source_ohm") or 0.0)
                        for dn, r in reachable
                        for tm in g.nets[dn].terminals
                        if _pin_spec_for(g.nodes[tm.ref], tm).get("role") in ("cmos_out", "cmos_io", "analog_out")
                        and (r + float(_pin_spec_for(g.nodes[tm.ref], tm).get("r_source_ohm") or 0.0)) > 0
                    ]
                    if r_paths:
                        r_eff = min(r_paths)
                        tr_ns = 2.2 * r_eff * c_tot_f * 1e9
                        if tr_ns > float(max_rise_ns):
                            add("VIOLATION", scope, "rc-rise-time",
                                f"{t_rx.ref}.{t_rx.pin} on {nn.short_name}: RC rise time {tr_ns:.0f} ns (R={r_eff:g} ohm, C={c_tot_f * 1e12:.0f} pF) > {float(max_rise_ns):g} ns")

            # 3c) Pin absolute-max & ESD clamp / back-feed current across all power scenarios
            dom_name = ps_rx.get("domain")
            v_abs_max = ps_rx.get("v_abs_max")
            v_abs_min = ps_rx.get("v_abs_min")
            five_v_tol = bool(ps_rx.get("five_v_tolerant", False))
            clamp_plus = float(ps_rx.get("domain_plus_v", 0.3))
            clamp_max_ma = float(ps_rx.get("clamp_max_ma", 2.0))
            if dom_name is None and v_abs_max is None and v_abs_min is None:
                continue
            backfeed_pins_checked += 1

            dom_net = None
            if dom_name:
                try:
                    dom_net = g.resolve_net(str(dom_name))
                except Uncheckable as exc:
                    add("UNCHECKABLE", scope, "pin-domain", f"{t_rx.ref}.{t_rx.pin}: {exc}")
                    continue

            for scen_name, off_set in scenarios:
                # Find worst driving voltage reaching t_rx from OTHER pins/rails through series paths (+ connector r_source_ohm)
                for drv_net, r_ser in reachable:
                    for v_lo, v_hi, src_dom, r_src in _net_drivers_voltage(g, drv_net, (t_rx.ref, t_rx.pin), off_set):
                        r_tot = r_ser + r_src
                        # Absolute pin min check
                        if v_abs_min is not None and v_lo < float(v_abs_min) - 1e-6:
                            key = (t_rx.ref, t_rx.pin, f"vmin:{scen_name}")
                            if key not in seen_pin_issues:
                                seen_pin_issues.add(key)
                                add("VIOLATION", scope, "pin-undervoltage",
                                    f"{t_rx.ref}.{t_rx.pin} on {nn.short_name} ({scen_name}): reaches {v_lo:g} V < v_abs_min {float(v_abs_min):g} V")

                        # Effective upper limit on this pin in this scenario
                        eff_clamp: float | None = None
                        if dom_net is not None:
                            dom_v = _net_voltage_envelope(g, dom_net, off_set)
                            if dom_v is not None:
                                # Same physical rail tracks simultaneously; independent rails take worst-case corner (dom_v[0])
                                same_rail = src_dom is not None and src_dom == dom_net
                                ref_dom_v = dom_v[1] if same_rail else dom_v[0]
                                if five_v_tol and dom_v[0] > 0.5:
                                    eff_clamp = float(v_abs_max) if v_abs_max is not None else 5.5
                                else:
                                    eff_clamp = ref_dom_v + clamp_plus
                        if v_abs_max is not None:
                            eff_clamp = min(eff_clamp, float(v_abs_max)) if eff_clamp is not None else float(v_abs_max)

                        if eff_clamp is not None and v_hi > eff_clamp + 1e-6:
                            # Compute ESD clamp injection current through total series resistance (on-board + off-board r_source_ohm)
                            i_ma = 1e3 * (v_hi - eff_clamp) / max(r_tot, 1.0)
                            tag = "back-feed-power-off" if scen_name != "normal" else ("back-feed" if dom_net else "pin-overvoltage")
                            key = (t_rx.ref, t_rx.pin, f"{tag}:{scen_name}")
                            if key in seen_pin_issues:
                                continue
                            seen_pin_issues.add(key)
                            if r_tot <= 1.0 or i_ma > clamp_max_ma:
                                add("VIOLATION", scope, tag,
                                    f"{t_rx.ref}.{t_rx.pin} ({t_rx.fn or rx_role}) on {nn.short_name} [{scen_name}]: "
                                    f"driven up to {v_hi:g} V (via {short(drv_net)}, R_series={r_tot:g} ohm) vs clamp/max {eff_clamp:g} V "
                                    f"-> {i_ma:.1f} mA > {clamp_max_ma:g} mA limit")
                            else:
                                add("REVIEW", scope, "clamped-current-limited",
                                    f"{t_rx.ref}.{t_rx.pin} on {nn.short_name} [{scen_name}]: {v_hi:g} V > {eff_clamp:g} V "
                                    f"limited by {r_tot:g} ohm to {i_ma:.2f} mA (<= {clamp_max_ma:g} mA); verify ESD clamp rating & back-powering")

    # 4. Block Port Contract Verification (producer <-> consumer compatibility across shared nets)
    ports_by_net: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for b in g.blocks:
        for port in b.get("ports") or []:
            if not isinstance(port, dict) or not port.get("net"):
                continue
            try:
                rn = g.resolve_net(str(port["net"]))
            except Uncheckable:
                continue
            ports_by_net[rn].append((b["name"], port))

    port_links_checked = 0
    for rn, entries in sorted(ports_by_net.items()):
        if target_block is not None and not any(bn == target_block for bn, _ in entries):
            continue
        outs = [(bn, p) for bn, p in entries if p.get("dir") == "out"]
        ins = [(bn, p) for bn, p in entries if p.get("dir") == "in"]
        # Multiple producers on the same net without explicit ored=true
        if len(outs) > 1 and not all(p.get("ored") for _, p in outs):
            add("VIOLATION", scope, "port-multi-producer",
                f"net {short(rn)} has multiple output ports without 'ored': true -> {', '.join(bn for bn, _ in outs)}")
        if not outs or not ins:
            continue
        for out_bn, out_p in outs:
            # Voltage envelope containment: out.v_range must fit inside every consumer's allowed v_range
            ov = out_p.get("v_range")
            for in_bn, in_p in ins:
                port_links_checked += 1
                iv = in_p.get("v_range")
                if ov is not None and iv is not None:
                    olo, ohi = float(ov[0]), float(ov[-1])
                    ilo, ihi = float(iv[0]), float(iv[-1])
                    if olo < ilo - 1e-6 or ohi > ihi + 1e-6:
                        add("VIOLATION", in_bn, "port-voltage-mismatch",
                            f"{out_bn} outputs [{olo:g}, {ohi:g}] V on {short(rn)}, outside {in_bn} input contract [{ilo:g}, {ihi:g}] V")
                if out_p.get("ripple_max_mv") is not None and in_p.get("ripple_max_mv") is not None:
                    if float(out_p["ripple_max_mv"]) > float(in_p["ripple_max_mv"]) + 1e-6:
                        add("VIOLATION", in_bn, "port-ripple-mismatch",
                            f"{out_bn} ripple {out_p['ripple_max_mv']:g} mV exceeds {in_bn} limit {in_p['ripple_max_mv']:g} mV on {short(rn)}")
                if out_p.get("logic") and in_p.get("logic"):
                    try:
                        ofam = _logic_thresholds(g, out_p["logic"])
                        ifam = _logic_thresholds(g, in_p["logic"])
                    except Uncheckable as exc:
                        add("UNCHECKABLE", in_bn, "port-logic", str(exc))
                        continue
                    if ofam and ifam:
                        if ofam.get("voh_min") is not None and ifam.get("vih_min") is not None and float(ofam["voh_min"]) < float(ifam["vih_min"]):
                            add("VIOLATION", in_bn, "port-logic-mismatch",
                                f"{out_bn} ({out_p['logic']} V_OH>={ofam['voh_min']:g}V) cannot guarantee HIGH for {in_bn} ({in_p['logic']} V_IH>={ifam['vih_min']:g}V) on {short(rn)}")
                        if ofam.get("vol_max") is not None and ifam.get("vil_max") is not None and float(ofam["vol_max"]) > float(ifam["vil_max"]):
                            add("VIOLATION", in_bn, "port-logic-mismatch",
                                f"{out_bn} ({out_p['logic']} V_OL<={ofam['vol_max']:g}V) exceeds LOW threshold of {in_bn} ({in_p['logic']} V_IL<={ifam['vil_max']:g}V) on {short(rn)}")
            # Aggregate current budget across all consumers on this net
            if out_p.get("i_max_a") is not None:
                demands = [(in_bn, float(in_p["i_max_a"])) for in_bn, in_p in ins if in_p.get("i_max_a") is not None]
                total_need = sum(a for _, a in demands)
                if total_need > float(out_p["i_max_a"]) + 1e-6:
                    add("VIOLATION", out_bn, "port-current-overload",
                        f"{out_bn} supplies up to {float(out_p['i_max_a']):g} A on {short(rn)}, but consumers demand {total_need:.3g} A ({', '.join(f'{n}:{a:g}A' for n, a in demands)})")

    cov = (
        f"pin_specs={checked_pins}, logic_pairs={logic_pairs_checked}, "
        f"clamped_pins={backfeed_pins_checked}, port_links={port_links_checked}, "
        f"power_scenarios={len(scenarios)}"
    )
    return _summarize("c2_interface", "C2 Topology, Pin Interface, Logic & Back-Feed", findings, cov)


# ---------------------------------------------------------------------------
# C3: Unified KCL/KVL Solver (Linear MNA + Whole-Board Power Flow + Energy Balance)
# ---------------------------------------------------------------------------

CHIP_RESISTOR = {
    "01005": (0.031, 15.0), "0201": (0.05, 25.0), "0402": (0.0625, 50.0),
    "0603": (0.1, 75.0), "0805": (0.125, 150.0), "1206": (0.25, 200.0),
    "1210": (0.5, 200.0), "2010": (0.75, 200.0), "2512": (1.0, 200.0),
}


def _gauss_solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Solve linear system A*x = b with partial pivoting. Returns None if singular."""
    n = len(b)
    if n == 0:
        return []
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-14:
            return None
        if piv != col:
            m[col], m[piv] = m[piv], m[col]
        div = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= div
        for r in range(n):
            if r != col and m[r][col] != 0.0:
                fac = m[r][col]
                for j in range(col, n + 1):
                    m[r][j] -= fac * m[col][j]
    return [m[i][n] for i in range(n)]


def solve_linear_mna(
    g: BoardGraph,
    fixed_volts: dict[str, float],
    resistor_override: dict[str, float] | None = None,
) -> tuple[dict[str, float], dict[str, tuple[float, float, float]], list[str]]:
    """Solve arbitrary passive resistor subnetworks via Modified Nodal Analysis (KCL: G*v = i).

    Only intermediate nets without active voltage-forcing pins (L, Q, D, power_out, output) are solved
    as passive nodes; optional pin_specs.r_in_ohm adds input-impedance loading to GND.
    Returns (all_known_volts, resistor_stress={ref: (v_drop, i_a, p_w)}, singular_nets).
    """
    overrides = resistor_override or {}
    # Identify 2-pin resistors with known finite positive resistance (skipped if overridden to inf = open fault)
    resistors: list[tuple[str, str, str, float]] = []
    for ref, cn in sorted(g.nodes.items()):
        if not cn.is_a("R") or len(cn.pins) != 2:
            continue
        rv = overrides.get(ref, ohms(cn.value))
        if rv is None or rv < 0 or math.isinf(rv):
            continue
        ends = [p.net for p in cn.pins.values()]
        if ends[0] == ends[1]:
            continue
        resistors.append((ref, ends[0], ends[1], max(float(rv), 1e-6)))

    # Mark nets that are fixed (Dirichlet boundaries)
    known: dict[str, float] = {}
    for nname, nn in g.nets.items():
        if nn.is_gnd:
            known[nname] = 0.0
    known.update(fixed_volts)

    # Identify candidate unknown nets that can be legitimately solved as linear passive nodes
    def is_passive_solvable(nname: str) -> bool:
        if nname in known:
            return False
        nn = g.nets[nname]
        for t in nn.terminals:
            cn = g.nodes[t.ref]
            if cn.is_a("R") or cn.is_a("C") or cn.is_a("TP"):
                continue
            ps = _pin_spec_for(cn, t)
            role = ps.get("role", "")
            if role in ("cmos_in", "analog_in", "en", "fb", "passive"):
                continue
            if not role and cn.is_a("U") and t.kicad_type.lower() in ("input", "bidirectional", "passive"):
                continue
            return False  # active driver, inductor, FET, diode, connector -> not a pure resistor node
        return True

    adj: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for _, na, nb, rv in resistors:
        g_cond = 1.0 / rv
        adj[na].append((nb, g_cond))
        adj[nb].append((na, g_cond))

    unknown_candidates = {n for n in adj if is_passive_solvable(n)}
    # Partition unknown_candidates into connected components so one floating island never corrupts solvable islands
    visited: set[str] = set()
    singular: list[str] = []
    solved = dict(known)

    for start in sorted(unknown_candidates):
        if start in visited:
            continue
        comp: list[str] = []
        touches_known = False
        touches_non_solvable = False
        stack = [start]
        visited.add(start)
        while stack:
            u = stack.pop()
            comp.append(u)
            for nb, _ in adj[u]:
                if nb in known:
                    touches_known = True
                elif nb in unknown_candidates:
                    if nb not in visited:
                        visited.add(nb)
                        stack.append(nb)
                else:
                    touches_non_solvable = True
        if touches_non_solvable:
            continue  # connected to an unmodeled active net; do not invent a voltage
        if not touches_known:
            singular.extend(comp)
            continue
        idx = {n: i for i, n in enumerate(comp)}
        m = len(comp)
        mat = [[0.0] * m for _ in range(m)]
        rhs = [0.0] * m
        for u in comp:
            iu = idx[u]
            for nb, g_cond in adj[u]:
                mat[iu][iu] += g_cond
                if nb in known:
                    rhs[iu] += g_cond * known[nb]
                elif nb in idx:
                    mat[iu][idx[nb]] -= g_cond
            # Add optional pin input resistance to GND (models ADC/op-amp loading of dividers)
            for t in g.nets[u].terminals:
                ps = _pin_spec_for(g.nodes[t.ref], t)
                if ps.get("r_in_ohm") and float(ps["r_in_ohm"]) > 0:
                    mat[iu][iu] += 1.0 / float(ps["r_in_ohm"])
        vec = _gauss_solve(mat, rhs)
        if vec is None:
            singular.extend(comp)
        else:
            for u, val in zip(comp, vec):
                solved[u] = val

    # Compute voltage drop, current, and power for every resistor whose endpoints are both solved
    r_stress: dict[str, tuple[float, float, float]] = {}
    for ref, na, nb, rv in resistors:
        if na in solved and nb in solved:
            dv = abs(solved[na] - solved[nb])
            ia = dv / rv
            pw = dv * ia
            r_stress[ref] = (dv, ia, pw)
    return solved, r_stress, singular


def _block_v_range(g: BoardGraph, net_name: str) -> tuple[float, float]:
    rnet = g.resolve_net(net_name)
    nn = g.nets[rnet]
    if nn.is_gnd:
        return (0.0, 0.0)
    if nn.v_range is None:
        raise Uncheckable(f"net {short(rnet)} has no v_range")
    return nn.v_range


def _node_limits(g: BoardGraph, ref: str, role: str) -> dict[str, Any]:
    from board_graph import BLOCK_LIMIT_NEEDS
    if ref not in g.nodes:
        raise Uncheckable(f"node {ref} not in netlist")
    cn = g.nodes[ref]
    has_rth_chain = cn.limits.get("rth_jc") is not None and cn.limits.get("rth_sa") is not None
    lack = [k for k in BLOCK_LIMIT_NEEDS[role] if cn.limits.get(k) is None and not (k == "rth_ja" and has_rth_chain)]
    if not cn.source:
        lack.append("source")
    if lack:
        raise Uncheckable(f"{ref}: missing {', '.join(lack)}")
    return cn.limits


def _buck_loss_w(
    g: BoardGraph,
    b: dict[str, Any],
    i_out: float,
    vin: float,
    vout: float,
    rds_scale: float | None = None,
) -> tuple[float, float]:
    from board_graph import parse_range
    ic = b["ic"]
    p = _node_limits(g, ic, "buck")
    coil_hit = g.coil_of(b)
    if not coil_hit:
        raise Uncheckable(f"block '{b['name']}': no inductor on switch pin of {ic}")
    q = _node_limits(g, coil_hit[0], "inductor")
    dcr_ohm = float(q["dcr_mohm"]) / 1e3
    duty = min(1.0, vout / vin) if vin > 0 else 1.0
    if p.get("efficiency") and rds_scale is None:
        eff = float(p["efficiency"])
        g.assumed[f"{ic}: efficiency {eff:g} holds at this input voltage and load"] = None
        ic_loss = max(0.0, vout * i_out * (1.0 / eff - 1.0) - i_out * i_out * dcr_ohm)
        return ic_loss, i_out * i_out * dcr_ohm
    if rds_scale is not None:
        hot = rds_scale
    else:
        hot = 1.0 if p.get("rds_is_hot") else 1.6
        if hot > 1.0:
            g.assumed["R_DS(on) rises 1.6x from 25 C to hot (refined by C6 electro-thermal loop)"] = None
    t_sw = float(p.get("t_sw_ns") or 20.0)
    if p.get("t_sw_ns") is None:
        g.assumed[f"{ic}: 20 ns switching transition (t_sw_ns) and 30 ns dead time per edge"] = None
    c_sw = float(p.get("c_sw_pf") or 270.0)
    if p.get("c_sw_pf") is None:
        g.assumed[f"{ic}: 270 pF equivalent switch-node capacitance (c_sw_pf)"] = None
    f_hz = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")[1] * 1e3
    cond = i_out * i_out * (duty * float(p["rds_hs_mohm"]) + (1.0 - duty) * float(p["rds_ls_mohm"])) / 1e3 * hot
    sw = 0.5 * vin * i_out * t_sw * 1e-9 * f_hz + 0.8 * i_out * 60e-9 * f_hz + c_sw * 1e-12 * vin * vin * f_hz
    iq_w = vin * float(p.get("iq_ma") or 1.0) / 1e3
    g.assumed["estimated buck IC loss carries a 25% margin; supply datasheet 'efficiency' to override"] = None
    return 1.25 * (cond + sw + iq_w), i_out * i_out * dcr_ohm


def _boost_loss_w(
    g: BoardGraph,
    b: dict[str, Any],
    i_out: float,
    vin: float,
    vout: float,
    rds_scale: float | None = None,
) -> tuple[float, float, float]:
    """Return (ic_loss_w, inductor_loss_w, i_inductor_avg) for a boost converter."""
    from board_graph import parse_range
    ic = b["ic"]
    p = _node_limits(g, ic, "boost")
    coil_hit = g.coil_of(b)
    if not coil_hit:
        raise Uncheckable(f"block '{b['name']}': no inductor on switch pin of {ic}")
    q = _node_limits(g, coil_hit[0], "inductor")
    dcr_ohm = float(q["dcr_mohm"]) / 1e3
    if vin <= 0 or vin >= vout:
        raise Uncheckable(f"boost '{b['name']}': V_in ({vin:g} V) must be strictly below V_out ({vout:g} V)")
    duty = 1.0 - vin / vout
    i_l = i_out / max(1.0 - duty, 1e-3)
    if p.get("efficiency") and rds_scale is None:
        eff = float(p["efficiency"])
        g.assumed[f"{ic}: efficiency {eff:g} holds at this operating point"] = None
        total = vout * i_out * (1.0 / eff - 1.0)
        l_loss = i_l * i_l * dcr_ohm
        return max(0.0, total - l_loss), l_loss, i_l
    hot = rds_scale if rds_scale is not None else (1.0 if p.get("rds_is_hot") else 1.6)
    f_hz = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")[1] * 1e3
    t_sw = float(p.get("t_sw_ns") or 20.0)
    cond_ls = i_l * i_l * duty * float(p["rds_ls_mohm"]) / 1e3 * hot
    if p.get("rds_hs_mohm"):
        cond_hs = i_l * i_l * (1.0 - duty) * float(p["rds_hs_mohm"]) / 1e3 * hot
    else:
        vf_diode = float(p.get("diode_vf_v") or 0.5)
        cond_hs = vf_diode * i_out
    sw = 0.5 * vout * i_l * t_sw * 1e-9 * f_hz
    iq_w = vin * float(p.get("iq_ma") or 1.0) / 1e3
    return 1.25 * (cond_ls + cond_hs + sw + iq_w), i_l * i_l * dcr_ohm, i_l


def _fet_bridge_loss_w(g: BoardGraph, b: dict[str, Any], ref: str, vin_hi: float, rds_scale: float = 1.0) -> float:
    """Full switching MOSFET loss: conduction + VI crossover + body-diode dead-time + Q_rr + C_oss."""
    role = b["type"]
    p = _node_limits(g, ref, role)
    i_rms = float(b["current_a"])
    f_hz = float(b["fsw_khz"]) * 1e3
    # Stall / 100% duty conservative bound by default; sinusoidal 3-phase shares I_rms^2 / 2 per switch if stall_worst_case=False
    share = 1.0 if b.get("stall_worst_case", True) else 0.5
    cond = (i_rms * i_rms * share) * (float(p["rds_hot_mohm"]) / 1e3) * rds_scale
    sw = 0.5 * vin_hi * i_rms * (float(p["t_on_ns"]) + float(p["t_off_ns"])) * 1e-9 * f_hz
    # Optional full power-electronics terms: dead-time body diode, reverse recovery Q_rr, output capacitance C_oss
    t_dead_ns = float(b.get("t_dead_ns") or p.get("t_dead_ns") or 0.0)
    vsd_v = float(p.get("vsd_v") or 0.9)
    dead = 2.0 * vsd_v * i_rms * t_dead_ns * 1e-9 * f_hz if t_dead_ns > 0 else 0.0
    qrr_nc = float(p.get("qrr_nc") or 0.0)
    qrr_w = qrr_nc * 1e-9 * vin_hi * f_hz if qrr_nc > 0 else 0.0
    coss_pf = float(p.get("coss_pf") or 0.0)
    coss_w = 0.5 * coss_pf * 1e-12 * vin_hi * vin_hi * f_hz if coss_pf > 0 else 0.0
    if t_dead_ns == 0 and qrr_nc == 0 and coss_pf == 0:
        g.assumed[f"{b['name']}: bridge loss excludes dead-time, Q_rr, and C_oss (supply t_dead_ns, qrr_nc, coss_pf for full physics)"] = None
    return cond + sw + dead + qrr_w + coss_w


def solve_power_network(
    g: BoardGraph,
    rds_scale_by_ref: dict[str, float] | None = None,
    supply_override: dict[str, float] | None = None,
    include_copper_parasitics: bool = False,
) -> dict[str, Any]:
    """Solve coupled voltages + currents across all power blocks at corner 0 (min Vin) and corner 1 (max Vin).

    Returns dict with per-corner solved net voltages, branch currents, block losses, energy balance, and MNA results.
    """
    rds_map = rds_scale_by_ref or {}
    feeds: set[str] = set()
    for sname in g.supplies:
        feeds.add(g.resolve_net(sname))
    makers: dict[str, dict[str, Any]] = {}
    for b in g.blocks:
        if b.get("out") and b["type"] in ("buck", "boost", "linear", "series", "filter", "switch"):
            makers.setdefault(g.resolve_net(str(b["out"])), b)

    # First verify acyclic current tree and collect peak/continuous demands
    amps_cont: dict[str, float] = {}
    amps_peak: dict[str, float] = {}
    busy: set[str] = set()

    def load_on(net: str, peak: bool) -> float:
        cache = amps_peak if peak else amps_cont
        if net in cache:
            return cache[net]
        if net in busy:
            raise Uncheckable(f"power loop detected on net {short(net)}")
        busy.add(net)
        try:
            tot = 0.0
            for b in g.blocks:
                if not b.get("in") or b["type"] in ("clamp", "other", "mcu", "interface", "sensor", "analog"):
                    continue
                if g.resolve_net(str(b["in"])) != net:
                    continue
                tot += block_drawn(b, peak)
        finally:
            busy.discard(net)
        cache[net] = tot
        return tot

    def block_out_i(b: dict[str, Any], peak: bool) -> float:
        down = load_on(g.resolve_net(str(b["out"])), peak) if b.get("out") else 0.0
        base = float(b.get("current_a") or 0.0)
        pk = float(b.get("peak_a") or 0.0) if peak else 0.0
        return max(down, base, pk)

    def block_drawn(b: dict[str, Any], peak: bool) -> float:
        bt = b["type"]
        if bt in ("clamp", "other", "mcu", "interface", "sensor", "analog"):
            return 0.0
        if bt in ("half_bridge", "three_phase_bridge") or (bt in ("load", "switch") and not b.get("out")):
            amps = b.get("bus_current_a", b.get("current_a"))
            if amps is None or not str(b.get("source") or "").strip():
                raise Uncheckable(f"block '{b['name']}': current_a (or bus_current_a) and source required")
            return max(float(amps), float(b.get("peak_a") or 0.0)) if peak else float(amps)
        i = block_out_i(b, peak)
        if bt == "buck":
            lo = _block_v_range(g, str(b["in"]))[0]
            vout_hi = _block_v_range(g, str(b["out"]))[1]
            ic_w, l_w = _buck_loss_w(g, b, i, lo, sum(_block_v_range(g, str(b["out"]))) / 2, rds_map.get(b["ic"]))
            return (vout_hi * i + ic_w + l_w) / lo
        if bt == "boost":
            lo = _block_v_range(g, str(b["in"]))[0]
            vout_hi = _block_v_range(g, str(b["out"]))[1]
            ic_w, l_w, _ = _boost_loss_w(g, b, i, lo, sum(_block_v_range(g, str(b["out"]))) / 2, rds_map.get(b["ic"]))
            return (vout_hi * i + ic_w + l_w) / lo
        iq = float((g.nodes[b["ic"]].limits.get("iq_ma") if b.get("ic") in g.nodes else 0) or 0) / 1e3
        return i + iq

    for fnet in feeds:
        load_on(fnet, False)
        load_on(fnet, True)

    corners: dict[int, dict[str, Any]] = {}
    for corner in (0, 1):
        volts: dict[str, float] = {}
        for fnet in feeds:
            if supply_override and fnet in supply_override:
                volts[fnet] = supply_override[fnet]
            else:
                volts[fnet] = _block_v_range(g, fnet)[corner]
        amps: dict[str, float] = defaultdict(float)
        loss_by_block: dict[str, float] = {}
        ic_loss_by_ref: dict[str, float] = {}
        copper_loss_w = 0.0
        useful = 0.0

        for _ in range(200):
            before = dict(volts)
            for net, b in makers.items():
                if net in feeds:
                    continue
                bt = b["type"]
                i = amps[net]
                if bt in ("buck", "boost", "linear"):
                    volts[net] = sum(_block_v_range(g, str(b["out"]))) / 2
                else:
                    pref = b.get("part") or b.get("l") or ""
                    p = g.nodes[pref].limits if pref in g.nodes else {}
                    r_key = {"filter": "dcr_mohm", "switch": "rds_hot_mohm"}.get(bt, "r_mohm")
                    r_ohm = float(p.get(r_key) or 0.0) / 1e3 * (rds_map.get(pref, 1.0) if bt == "switch" else 1.0)
                    vf = float(p.get("vf_v") or 0.0)
                    in_net = g.resolve_net(str(b["in"]))
                    v_in = volts.get(in_net, _block_v_range(g, in_net)[corner])
                    r_cu = 0.0
                    if include_copper_parasitics:
                        r_cu += float(g.nets[net].parasitics.get("r_mohm_total") or 0.0) / 1e3
                        if in_net in feeds:
                            r_cu += float(g.nets[in_net].parasitics.get("r_mohm_total") or 0.0) / 1e3
                    volts[net] = v_in - vf - i * (r_ohm + r_cu)

            fresh: dict[str, float] = defaultdict(float)
            loss_by_block = {}
            ic_loss_by_ref = {}
            useful = 0.0
            copper_loss_w = 0.0

            for b in g.blocks:
                bt = b["type"]
                if not b.get("in") or bt in ("clamp", "other", "mcu", "interface", "sensor", "analog"):
                    continue
                in_net = g.resolve_net(str(b["in"]))
                vin = volts.get(in_net, _block_v_range(g, in_net)[corner])
                if vin <= 0:
                    raise Uncheckable(f"working point collapsed: {short(in_net)} <= 0 V at corner {corner}")
                if not b.get("out") or bt in ("half_bridge", "three_phase_bridge"):
                    dr = block_drawn(b, False)
                    fresh[in_net] += dr
                    b_loss = 0.0
                    if bt == "half_bridge" and b.get("fsw_khz") and b.get("current_a"):
                        l_hi = _fet_bridge_loss_w(g, b, b["high"], vin, rds_map.get(b["high"], 1.0))
                        b_loss = min(vin * dr, l_hi)
                        ic_loss_by_ref[b["high"]] = l_hi
                        ic_loss_by_ref[b["low"]] = _fet_bridge_loss_w(g, b, b["low"], vin, rds_map.get(b["low"], 1.0))
                    elif bt == "three_phase_bridge" and b.get("fsw_khz") and b.get("current_a"):
                        # 3 phases conduct simultaneously; total bridge dissipation is sum over 3 active FETs at a time
                        fets = list(dict.fromkeys((b.get("high_fets") or []) + (b.get("low_fets") or [])))
                        per_fet = {r: _fet_bridge_loss_w(g, b, r, vin, rds_map.get(r, 1.0)) for r in fets}
                        ic_loss_by_ref.update(per_fet)
                        b_loss = min(vin * dr, sum(per_fet.values()) / 2.0)
                    elif bt == "switch":
                        p = _node_limits(g, b["part"], "switch")
                        b_loss = dr * dr * (float(p["rds_hot_mohm"]) / 1e3) * rds_map.get(b["part"], 1.0)
                        ic_loss_by_ref[b["part"]] = b_loss
                    loss_by_block[b["name"]] = b_loss
                    useful += vin * dr - b_loss
                    continue

                out_net = g.resolve_net(str(b["out"]))
                i = amps[out_net] if makers.get(out_net) is b else 0.0
                if bt == "buck":
                    ic_w, l_w = _buck_loss_w(g, b, i, vin, volts[out_net], rds_map.get(b["ic"]))
                    loss_by_block[b["name"]] = ic_w + l_w
                    ic_loss_by_ref[b["ic"]] = ic_w
                    fresh[in_net] += (volts[out_net] * i + ic_w + l_w) / vin
                elif bt == "boost":
                    ic_w, l_w, _ = _boost_loss_w(g, b, i, vin, volts[out_net], rds_map.get(b["ic"]))
                    loss_by_block[b["name"]] = ic_w + l_w
                    ic_loss_by_ref[b["ic"]] = ic_w
                    fresh[in_net] += (volts[out_net] * i + ic_w + l_w) / vin
                else:
                    iq = float((g.nodes[b["ic"]].limits.get("iq_ma") if b.get("ic") in g.nodes else 0) or 0) / 1e3
                    b_loss = (vin - volts[out_net]) * i + vin * iq
                    loss_by_block[b["name"]] = b_loss
                    ref = b.get("ic") or b.get("part") or b.get("l")
                    if ref:
                        ic_loss_by_ref[ref] = b_loss
                    fresh[in_net] += i + iq

            delta = max([abs(fresh[n] - amps[n]) for n in fresh] + [abs(volts[n] - before.get(n, 0.0)) for n in volts] + [0.0])
            amps = fresh
            if delta < 1e-9:
                break
        else:
            raise Uncheckable(f"power network did not converge at corner {corner} (unstable or overloaded source)")

        p_in = sum(volts[n] * amps[n] for n in feeds)
        p_loss = sum(loss_by_block.values()) + copper_loss_w
        gap = p_in - useful - p_loss
        mna_v, mna_r, singular = solve_linear_mna(g, volts)
        # Compute worst-case resistor tolerance corners (+tol / -tol on upper vs lower legs) for intermediate MNA nodes
        r_tol = float(g.spec.get("r_tol") or 0.0)
        mna_v_lo, mna_v_hi = dict(mna_v), dict(mna_v)
        if r_tol > 0:
            up_hi: dict[str, float] = {}
            up_lo: dict[str, float] = {}
            for ref, cn in g.nodes.items():
                if cn.is_a("R") and len(cn.pins) == 2 and (rv := ohms(cn.value)):
                    ends = [p.net for p in cn.pins.values()]
                    touches_gnd = any(is_ground(x) for x in ends)
                    up_hi[ref] = rv * (1.0 + r_tol if touches_gnd else 1.0 - r_tol)
                    up_lo[ref] = rv * (1.0 - r_tol if touches_gnd else 1.0 + r_tol)
            v_hi_tol, _, _ = solve_linear_mna(g, volts, resistor_override=up_hi)
            v_lo_tol, _, _ = solve_linear_mna(g, volts, resistor_override=up_lo)
            for k in mna_v:
                mna_v_hi[k] = max(mna_v[k], v_hi_tol.get(k, mna_v[k]), v_lo_tol.get(k, mna_v[k]))
                mna_v_lo[k] = min(mna_v[k], v_hi_tol.get(k, mna_v[k]), v_lo_tol.get(k, mna_v[k]))
        corners[corner] = {
            "volts": volts,
            "mna_volts": mna_v,
            "mna_volts_lo": mna_v_lo,
            "mna_volts_hi": mna_v_hi,
            "mna_resistors": mna_r,
            "singular": singular,
            "amps": dict(amps),
            "loss_by_block": loss_by_block,
            "ic_loss_by_ref": ic_loss_by_ref,
            "p_in": p_in,
            "p_load": useful,
            "p_loss": p_loss,
            "energy_gap": gap,
        }

    return {"corners": corners, "amps_cont": amps_cont, "amps_peak": amps_peak, "feeds": feeds, "makers": makers}


def check_c3_kcl_solver(g: BoardGraph, target_block: str | None = None, include_copper: bool = False) -> CheckSummary:
    from board_graph import Finding, _summarize

    findings: list[Finding] = []
    scope = target_block or "board"
    add = lambda lv, sc, rule, txt: findings.append(Finding("c3_kcl_solver", lv, sc, rule, txt))

    if target_block is not None:
        # Standalone block check: solve MNA on known net ranges for this block
        fixed = {nn.name: nn.v_range[1] for nn in g.nets.values() if nn.v_range is not None}
        mna_v, mna_r, singular = solve_linear_mna(g, fixed)
        g.solution = {"standalone_mna": (mna_v, mna_r), "corners": {}}
        add("INFO", scope, "standalone-mna", f"solved {len(mna_v)} nets and {len(mna_r)} resistors (whole-board power balance requires full-board check)")
        return _summarize("c3_kcl_solver", "C3 KCL/KVL Network Solver & Energy Balance", findings, f"standalone block '{target_block}': {len(mna_r)} resistors solved")

    try:
        sol = solve_power_network(g, include_copper_parasitics=include_copper)
    except Uncheckable as exc:
        msg = str(exc)
        lv = "VIOLATION" if ("power loop" in msg or "collapsed" in msg or "did not converge" in msg or "strictly below" in msg) else "UNCHECKABLE"
        add(lv, "board", "power-solve", msg)
        g.solution = {}
        return _summarize("c3_kcl_solver", "C3 KCL/KVL Network Solver & Energy Balance", findings, "power solve failed")

    g.solution = sol
    for corner, label in ((0, "min Vin"), (1, "max Vin")):
        c = sol["corners"][corner]
        p_in, p_ld, p_ls, gap = c["p_in"], c["p_load"], c["p_loss"], c["energy_gap"]
        if abs(gap) > 0.001 * max(p_in, 1e-9):
            add("VIOLATION", "board", "energy-imbalance",
                f"[{label}] P_in={p_in:.3f} W != P_load({p_ld:.3f} W) + P_loss({p_ls:.3f} W) (gap {gap:+.4f} W)")
        else:
            add("INFO", "board", "energy-balance",
                f"[{label}] P_in={p_in:.2f} W = loads {p_ld:.2f} W + losses {p_ls:.2f} W (gap {gap:+.4f} W)")
        for net, blk in sol["makers"].items():
            lo, hi = _block_v_range(g, net)
            v = c["volts"][net]
            if not lo - 0.02 <= v <= hi + 0.02:
                add("VIOLATION", blk["name"], "rail-voltage-drift",
                    f"[{label}] {short(net)} settles at {v:.2f} V, outside declared [{lo:g}, {hi:g}] V")
        if c["singular"]:
            add("REVIEW", "board", "floating-resistor-island",
                f"[{label}] {len(c['singular'])} passive net(s) have no path to any known voltage/GND: {', '.join(short(x) for x in c['singular'][:5])}")

    n_mna = len(sol["corners"][1]["mna_volts"])
    n_res = len(sol["corners"][1]["mna_resistors"])
    return _summarize("c3_kcl_solver", "C3 KCL/KVL Network Solver & Energy Balance", findings,
                      f"{len(sol['makers'])} regulated/series rails, {n_mna} MNA nets, {n_res} resistors solved")


# ---------------------------------------------------------------------------
# C4: Component Absolute-Max Stress, Derating & Protection Coordination
# ---------------------------------------------------------------------------

def _limit_check(add, scope: str, rule: str, label: str, val: float, lim: float, unit: str, tight: float = 0.8) -> None:
    ratio = val / lim if lim > 0 else math.inf
    if ratio > 1.0:
        add("VIOLATION", scope, rule, f"{label}: {val:.3g} {unit} > {lim:.3g} {unit} ({100 * ratio:.0f}%)")
    elif ratio > tight:
        add("REVIEW", scope, f"{rule}-tight", f"{label}: {val:.3g} {unit} of {lim:.3g} {unit} ({100 * ratio:.0f}%)")


def check_c4_stress(g: BoardGraph, target_block: str | None = None) -> CheckSummary:
    from board_graph import Finding, _summarize, parse_range, parse_si

    findings: list[Finding] = []
    add = lambda lv, sc, rule, txt: findings.append(Finding("c4_stress", lv, sc, rule, txt))
    selected = [b for b in g.blocks if target_block is None or b["name"] == target_block]
    sol = getattr(g, "solution", {}) or {}
    amps_cont = sol.get("amps_cont", {})
    amps_peak = sol.get("amps_peak", {})
    ta_max = g.ambient_c[1] if g.ambient_c else 25.0

    def out_i(b: dict[str, Any], peak: bool = False) -> float:
        cache = amps_peak if peak else amps_cont
        down = cache.get(g.resolve_net(str(b["out"])), 0.0) if b.get("out") else 0.0
        return max(down, float(b.get("current_a") or 0.0), float(b.get("peak_a") or 0.0) if peak else 0.0)

    blocks_checked = 0
    for b in selected:
        bt, name = b["type"], b["name"]
        try:
            if bt == "buck":
                blocks_checked += 1
                ic = b["ic"]
                p = _node_limits(g, ic, "buck")
                coil_hit = g.coil_of(b)
                if not coil_hit:
                    raise Uncheckable(f"no inductor on switch pin of {ic}")
                coil_ref, _, out_net = coil_hit
                q = _node_limits(g, coil_ref, "inductor")
                ind = parse_si(g.nodes[coil_ref].value, "H")
                if not ind:
                    raise Uncheckable(f"{coil_ref}: cannot parse inductance from '{g.nodes[coil_ref].value}'")
                lo, hi = _block_v_range(g, str(b["in"]))
                vmin, vmax = _block_v_range(g, str(b["out"]))
                if lo < float(p["vin_min"]) or hi > float(p["vin_max"]):
                    add("VIOLATION", name, "vin-range", f"{ic} input [{lo:g}, {hi:g}] V outside [{p['vin_min']:g}, {p['vin_max']:g}] V")
                fmin, fmax = (x * 1e3 for x in parse_range(p["fsw_khz"], f"{ic}.fsw_khz"))
                if fmin == fmax:
                    fmin, fmax = 0.85 * fmin, 1.15 * fmax
                l_tol = float(q.get("tol", 0.2))
                ripple = vmax * (1.0 - vmax / hi) / (ind * (1.0 - l_tol) * fmin) if hi > vmax else 0.0
                i_c, i_pk = out_i(b, False), out_i(b, True)
                pk_total = i_pk + ripple / 2.0
                _limit_check(add, name, "iout-max", f"{ic} output", i_c, float(p["iout_max"]), "A")
                _limit_check(add, name, "ilim-min", f"{coil_ref} peak vs {ic} I_lim,min", pk_total, float(p["ilim_min"]), "A")
                _limit_check(add, name, "inductor-sat", f"{coil_ref} peak vs I_sat", pk_total, float(q["isat_a"]), "A")
                _limit_check(add, name, "inductor-rms", f"{coil_ref} RMS", math.sqrt(i_c * i_c + ripple * ripple / 12.0), float(q["irms_a"]), "A")
                if p.get("ton_min_ns") and vmin / hi / fmax * 1e9 < float(p["ton_min_ns"]):
                    add("VIOLATION", name, "ton-min", f"t_on {vmin / hi / fmax * 1e9:.0f} ns at {hi:g} V < t_on,min {p['ton_min_ns']:g} ns")
                if vmax >= lo or (1.0 - vmax / lo) / fmax * 1e9 < float(p.get("toff_min_ns") or 0):
                    add("VIOLATION", name, "dropout", f"{lo:g} V input leaves insufficient off-time for {vmax:g} V output")
                # Input & output capacitor RMS ripple current check (when i_rms_max_a is provided on rail capacitors)
                d_lo = min(1.0, vmax / lo)
                d_hi = min(1.0, vmin / hi)
                d_worst = 0.5 if d_hi <= 0.5 <= d_lo else min((d_lo, d_hi), key=lambda x: abs(x - 0.5))
                cin_rms = math.sqrt(d_worst * (1.0 - d_worst) * i_c * i_c + d_worst * ripple * ripple / 12.0)
                cout_rms = ripple / math.sqrt(12.0)
                for cap_label, rnet, i_req in (("input cap RMS", g.resolve_net(str(b["in"])), cin_rms), ("output cap RMS", out_net, cout_rms)):
                    rated_caps = [
                        float(g.nodes[t.ref].limits["i_rms_max_a"])
                        for t in g.nets[rnet].terminals
                        if g.nodes[t.ref].is_a("C") and g.nodes[t.ref].limits.get("i_rms_max_a") is not None
                    ]
                    if rated_caps:
                        _limit_check(add, name, "cap-ripple-current", f"{short(rnet)} {cap_label}", i_req, sum(rated_caps), "A")
                # Feedback divider worst-case corners
                fb = g.nodes[ic].pin_net(r"V?(FB|ADJ|SENSE)\d?")
                if fb and fb != out_net:
                    if p.get("vref") is None:
                        add("MISSING", name, "missing-vref", f"{ic}: vref required (feedback pin is on divider)")
                    else:
                        top = [t.ref for t in g.nets[fb].terminals if g.nodes[t.ref].is_a("R") and out_net in g.nodes[t.ref].other_nets(fb)]
                        low = [t.ref for t in g.nets[fb].terminals if g.nodes[t.ref].is_a("R") and any(is_ground(x) for x in g.nodes[t.ref].other_nets(fb))]
                        if len(top) == 1 and len(low) == 1 and (r1 := ohms(g.nodes[top[0]].value)) and (r2 := ohms(g.nodes[low[0]].value)):
                            tol = float(b.get("r_tol", 0.01))
                            vr_lo, vr_hi = parse_range(p["vref"], f"{ic}.vref")
                            v1 = vr_lo * (1.0 + r1 * (1.0 - tol) / (r2 * (1.0 + tol)))
                            v2 = vr_hi * (1.0 + r1 * (1.0 + tol) / (r2 * (1.0 - tol)))
                            if v1 < vmin or v2 > vmax:
                                add("VIOLATION", name, "fb-divider", f"{top[0]}/{low[0]} sets [{v1:.2f}, {v2:.2f}] V outside [{vmin:g}, {vmax:g}] V")
                # EN/UVLO divider threshold vs V_in,min
                en = g.nodes[ic].pin_net(r"(EN|ENABLE|RUN|SHDN|UVLO)\d?(/.*)?")
                in_net = g.resolve_net(str(b["in"]))
                if en:
                    up = [t.ref for t in g.nets[en].terminals if g.nodes[t.ref].is_a("R") and in_net in g.nodes[t.ref].other_nets(en)]
                    dn = [t.ref for t in g.nets[en].terminals if g.nodes[t.ref].is_a("R") and any(is_ground(x) for x in g.nodes[t.ref].other_nets(en))]
                    if len(up) == 1 and len(dn) == 1 and (r1 := ohms(g.nodes[up[0]].value)) and (r2 := ohms(g.nodes[dn[0]].value)):
                        if p.get("ven_rise_v") is None:
                            add("MISSING", name, "missing-ven", f"{ic}: ven_rise_v needed for EN divider {up[0]}/{dn[0]}")
                        else:
                            v_start = parse_range(p["ven_rise_v"])[1] * (1.0 + r1 / r2)
                            if v_start > lo:
                                add("VIOLATION", name, "uvlo-too-high", f"{up[0]}/{dn[0]} starts {ic} at {v_start:.1f} V > V_in,min {lo:g} V")

            elif bt == "boost":
                blocks_checked += 1
                ic = b["ic"]
                p = _node_limits(g, ic, "boost")
                coil_hit = g.coil_of(b)
                if not coil_hit:
                    raise Uncheckable(f"no inductor on switch pin of {ic}")
                coil_ref = coil_hit[0]
                q = _node_limits(g, coil_ref, "inductor")
                ind = parse_si(g.nodes[coil_ref].value, "H")
                if not ind:
                    raise Uncheckable(f"{coil_ref}: cannot parse inductance from '{g.nodes[coil_ref].value}'")
                lo, hi = _block_v_range(g, str(b["in"]))
                vmin, vmax = _block_v_range(g, str(b["out"]))
                if lo < float(p["vin_min"]) or hi > float(p["vin_max"]):
                    add("VIOLATION", name, "vin-range", f"{ic} input [{lo:g}, {hi:g}] V outside [{p['vin_min']:g}, {p['vin_max']:g}] V")
                if hi >= vmin:
                    add("VIOLATION", name, "boost-vin-above-vout", f"boost {ic} V_in,max {hi:g} V >= V_out,min {vmin:g} V")
                fmin = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")[0] * 1e3
                l_tol = float(q.get("tol", 0.2))
                i_c, i_pk = out_i(b, False), out_i(b, True)
                # Boost physics: inductor average current is WORST at V_in,min; ripple peaks at D=0.5 (if in [D_min, D_max])
                d_max = 1.0 - lo / vmax
                d_min = max(0.0, 1.0 - hi / vmin)
                d_rip = 0.5 if d_min <= 0.5 <= d_max else min((d_min, d_max), key=lambda x: abs(x - 0.5))
                ripple_max = vmax * d_rip * (1.0 - d_rip) / (ind * (1.0 - l_tol) * fmin)
                ripple_at_lo = lo * d_max / (ind * (1.0 - l_tol) * fmin)
                i_l_max = i_pk / max(1.0 - d_max, 1e-3)
                pk_total = i_l_max + ripple_at_lo / 2.0
                _limit_check(add, name, "iout-max", f"{ic} output", i_c, float(p["iout_max"]), "A")
                _limit_check(add, name, "inductor-sat", f"{coil_ref} boost peak at V_in,min vs I_sat", pk_total, float(q["isat_a"]), "A")
                _limit_check(add, name, "ilim-min", f"{coil_ref} boost peak vs I_lim,min", pk_total, float(p["ilim_min"]), "A")
                _limit_check(add, name, "inductor-rms", f"{coil_ref} RMS at V_in,min", math.sqrt((i_c / max(1.0 - d_max, 1e-3)) ** 2 + ripple_max ** 2 / 12.0), float(q["irms_a"]), "A")

            elif bt == "linear":
                blocks_checked += 1
                ic = b["ic"]
                p = _node_limits(g, ic, "linear")
                lo, hi = _block_v_range(g, str(b["in"]))
                vmin, vmax = _block_v_range(g, str(b["out"]))
                if hi > float(p["vin_max"]):
                    add("VIOLATION", name, "vin-range", f"{ic} input {hi:g} V > vin_max {p['vin_max']:g} V")
                i_pk = out_i(b, True)
                need_vdo = float(p["vdo_v"]) * (i_pk / float(p["iout_max"]) if p.get("cmos_pass") else 1.0)
                if lo - vmax < need_vdo:
                    add("VIOLATION", name, "ldo-dropout", f"{ic} headroom {lo - vmax:.2f} V < dropout {need_vdo:.2f} V at {i_pk:.2g} A")
                _limit_check(add, name, "iout-max", f"{ic} output", i_pk, float(p["iout_max"]), "A")

            elif bt == "series":
                blocks_checked += 1
                ref = b["part"]
                p = _node_limits(g, ref, "series")
                i_c, i_pk = out_i(b, False), out_i(b, True)
                _limit_check(add, name, "series-current", f"{ref} current", i_c, float(p["i_max_a"]), "A")
                if p.get("p_max_w"):
                    w = i_c * float(p.get("vf_v") or 0.0) + i_c * i_c * float(p.get("r_mohm") or 0.0) / 1e3
                    _limit_check(add, name, "series-power", f"{ref} power", w, float(p["p_max_w"]), "W", tight=0.5)
                # Fuse I^2t coordination if declared
                if p.get("i2t_a2s") is not None:
                    for prot in b.get("protects") or []:
                        if prot in g.nodes and g.nodes[prot].limits.get("i2t_max_a2s") is not None:
                            if float(p["i2t_a2s"]) > float(g.nodes[prot].limits["i2t_max_a2s"]):
                                add("VIOLATION", name, "fuse-i2t-too-slow",
                                    f"fuse {ref} I^2t={p['i2t_a2s']:g} A^2s exceeds {prot} limit {g.nodes[prot].limits['i2t_max_a2s']:g} A^2s")

            elif bt in ("switch", "half_bridge", "three_phase_bridge"):
                blocks_checked += 1
                hi = _block_v_range(g, str(b["in"]))[1]
                v_top = hi + float(b.get("overshoot_v") or 0.0)
                fets = ([b["part"]] if bt == "switch" else [b["high"], b["low"]] if bt == "half_bridge"
                        else list((b.get("high_fets") or []) + (b.get("low_fets") or [])))
                for ref in dict.fromkeys(fets):
                    p = _node_limits(g, ref, bt)
                    _limit_check(add, name, "vds-max", f"{ref} V_DS", v_top, float(p["vds_max"]), "V")
                    if not b.get("overshoot_v"):
                        add("REVIEW", name, "ringing-unbounded", f"{ref}: no overshoot_v specified (static V_in={hi:g} V only; add switching ringing or run C7 PCB loop L*di/dt)")
                    if p.get("vgs_max") and b.get("vgs_drive_v") is not None:
                        _limit_check(add, name, "vgs-overvoltage", f"{ref} V_GS drive", float(b["vgs_drive_v"]), float(p["vgs_max"]), "V")
                    if p.get("i_max_a") and b.get("current_a") is not None:
                        _limit_check(add, name, "fet-current", f"{ref} current", float(b["current_a"]), float(p["i_max_a"]), "A")
                # Gate-drive average supply current & driver power
                if bt in ("half_bridge", "three_phase_bridge") and b.get("fsw_khz"):
                    f_hz = float(b["fsw_khz"]) * 1e3
                    n_per = 2 if (bt == "half_bridge" and b["high"] == b["low"]) else 1
                    i_gate = sum(float(g.nodes[r].limits["qg_nc"]) * 1e-9 * f_hz * n_per for r in fets if r in g.nodes and g.nodes[r].limits.get("qg_nc"))
                    if b.get("gate_supply_max_ma") is not None:
                        _limit_check(add, name, "gate-drive-current", f"{name} gate drive", i_gate * 1e3, float(b["gate_supply_max_ma"]), "mA")
                    else:
                        add("INFO", name, "gate-drive-current", f"{name} gate drive requires {i_gate * 1e3:.1f} mA average")

            elif bt == "clamp":
                blocks_checked += 1
                ref = b["part"]
                p = _node_limits(g, ref, "clamp")
                hi = _block_v_range(g, str(b["in"]))[1]
                if float(p["vrwm"]) < hi:
                    add("VIOLATION", name, "tvs-standoff", f"{ref} V_RWM {p['vrwm']:g} V < net max {hi:g} V")
                prot_list = b.get("protects") or []
                if not prot_list:
                    add("MISSING", name, "clamp-protects", f"{ref}: 'protects' list with v_abs_max is required")
                else:
                    weak = [(g.nodes[r].limits.get("v_abs_max") if r in g.nodes else None, r) for r in prot_list]
                    if any(v is None for v, _ in weak):
                        add("MISSING", name, "clamp-vabs", f"{ref}: v_abs_max missing for protected part(s)")
                    else:
                        v_min_prot, ref_min = min((float(v), r) for v, r in weak)
                        if float(p["vc_max"]) > v_min_prot:
                            add("VIOLATION", name, "tvs-clamp-too-high",
                                f"{ref} clamps at V_C={p['vc_max']:g} V > {ref_min} v_abs_max {v_min_prot:g} V")
        except Uncheckable as exc:
            add("UNCHECKABLE", name, "stress-input", str(exc))

    # MNA-backed resistor & capacitor stress across the board (or selected block)
    allowed_refs = None if target_block is None else set().union(*(g.block_members(b) for b in selected))
    # Build worst-case solved voltages per net across corners (or declared net ranges if standalone)
    v_lo_map: dict[str, float] = {}
    v_hi_map: dict[str, float] = {}
    if sol.get("corners"):
        for nname in g.nets:
            los = [sol["corners"][c].get("mna_volts_lo", sol["corners"][c]["mna_volts"])[nname] for c in (0, 1) if nname in sol["corners"][c]["mna_volts"]]
            his = [sol["corners"][c].get("mna_volts_hi", sol["corners"][c]["mna_volts"])[nname] for c in (0, 1) if nname in sol["corners"][c]["mna_volts"]]
            if los and his:
                v_lo_map[nname], v_hi_map[nname] = min(los), max(his)
    else:
        for nname, nn in g.nets.items():
            if nn.is_gnd:
                v_lo_map[nname] = v_hi_map[nname] = 0.0
            elif nn.v_range is not None:
                v_lo_map[nname], v_hi_map[nname] = nn.v_range

    res_checked = cap_checked = 0
    for ref, cn in sorted(g.nodes.items()):
        if allowed_refs is not None and ref not in allowed_refs:
            continue
        if cn.is_a("R") and len(cn.pins) == 2:
            rv = ohms(cn.value)
            size_m = re.search(r"(?<!\d)(01005|0201|0402|0603|0805|1206|1210|2010|2512)(?!\d|Metric)", cn.footprint)
            if not rv or rv < 1.0 or not size_m:
                continue
            ends = [p.net for p in cn.pins.values()]
            if ends[0] == ends[1] or ends[0] not in v_hi_map or ends[1] not in v_hi_map:
                continue
            res_checked += 1
            # Use exact MNA voltage drop when solved in corners, else worst-case envelope difference
            if sol.get("corners") and all(ref in sol["corners"][c]["mna_resistors"] for c in (0, 1)):
                dv = max(sol["corners"][c]["mna_resistors"][ref][0] for c in (0, 1))
            else:
                dv = max(abs(v_hi_map[ends[0]] - v_lo_map[ends[1]]), abs(v_hi_map[ends[1]] - v_lo_map[ends[0]]))
            p_max, v_max = CHIP_RESISTOR[size_m[1]]
            if cn.limits.get("p_max_w"):
                p_max = float(cn.limits["p_max_w"])
            if ta_max > 70.0:
                p_max *= max(0.01, (155.0 - ta_max) / 85.0)
            watts = dv * dv / rv
            if dv > v_max or watts > p_max:
                add("VIOLATION", target_block or "board", "resistor-stress",
                    f"{ref} {cn.value} ({size_m[1]}): {dv:.3g} V, {1e3 * watts:.3g} mW exceeds limit ({v_max:g} V, {1e3 * p_max:.0f} mW)")
            elif watts > 0.5 * p_max:
                add("REVIEW", target_block or "board", "resistor-tight",
                    f"{ref} {cn.value} ({size_m[1]}): {1e3 * watts:.3g} mW > 50% of {1e3 * p_max:.0f} mW")

        elif cn.is_a("C") and len(cn.pins) == 2:
            ends = [p.net for p in cn.pins.values()]
            if ends[0] == ends[1] or ends[0] not in v_hi_map or ends[1] not in v_hi_map:
                continue
            rm = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*V(?:DC)?(?![A-Za-z])", cn.value.replace(",", "."))
            v_rat = float(cn.limits["v_abs_max"]) if cn.limits.get("v_abs_max") else (float(rm[1]) if rm else None)
            if v_rat is None:
                continue
            cap_checked += 1
            stress = max(abs(v_hi_map[ends[0]] - v_lo_map[ends[1]]), abs(v_hi_map[ends[1]] - v_lo_map[ends[0]]))
            is_tant = bool(re.search(r"tant|CP_EIA", f"{cn.value} {cn.footprint}", re.I))
            derate = 0.5 if is_tant else 0.8
            if stress > v_rat:
                add("VIOLATION", target_block or "board", "cap-overvoltage", f"{ref} ({cn.value}): {stress:.2f} V > {v_rat:g} V rating")
            elif stress > derate * v_rat:
                add("REVIEW", target_block or "board", "cap-derating",
                    f"{ref} ({cn.value}): {stress:.2f} V is {100 * stress / v_rat:.0f}% of {v_rat:g} V ({'tantalum <=50%' if is_tant else 'MLCC <=80%'})")
            # Electrolytic / polymer Arrhenius 10 C life check when life_hours + t_rated_c are declared
            if cn.limits.get("life_hours") and cn.limits.get("t_rated_c"):
                l0 = float(cn.limits["life_hours"])
                t_rat = float(cn.limits["t_rated_c"])
                t_op = ta_max + float(cn.limits.get("self_heat_c") or 0.0)
                if t_op > t_rat:
                    add("VIOLATION", target_block or "board", "cap-overtemp",
                        f"{ref} ({cn.value}): operating {t_op:.1f} C > rated {t_rat:g} C")
                else:
                    life_h = l0 * (2.0 ** ((t_rat - t_op) / 10.0))
                    min_h = float(cn.limits.get("min_life_hours") or 10000.0)
                    if life_h < min_h:
                        add("REVIEW", target_block or "board", "cap-short-life",
                            f"{ref} ({cn.value}): Arrhenius life {life_h:.0f} h at {t_op:.1f} C < {min_h:.0f} h target")

    return _summarize("c4_stress", "C4 Absolute-Max Stress, Derating & Protection", findings,
                      f"{blocks_checked} power/protection blocks, {res_checked} resistors, {cap_checked} capacitors")

