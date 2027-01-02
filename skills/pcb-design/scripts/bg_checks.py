#!/usr/bin/env python3
"""Electrical/physical verification checks C2..C6 for board_graph.py (stdlib only, EXPERIMENTAL).

Imported by board_graph.py. Each check operates on a BoardGraph instance and returns a CheckSummary.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from bg_buckboost import behind_shunt, buck_boost_point, buck_boost_stress
from netlist_rules import (
    PORT_PIN,
    Netlist,
    Uncheckable,
    all_rules,
    is_ground,
    ohms,
    short,
)

if TYPE_CHECKING:
    from board_graph import BoardGraph, CheckSummary, ComponentNode, Finding, PinData


# ---------------------------------------------------------------------------
# Helpers shared across checks
# ---------------------------------------------------------------------------

NO_DRAW = ("clamp", "other")


def set_limit(g: BoardGraph, ref: str) -> tuple[float, str] | None:
    """Current limit that a resistor programs (eFuse, load switch, driver): (amps, resistor), from limits.i_max_from_r."""
    rule = g.nodes[ref].limits.get("i_max_from_r")
    if rule is None:
        return None
    if not isinstance(rule, dict):
        raise Uncheckable(f"{ref}: i_max_from_r must be {{\"ref\": resistor, \"amp_ohm\": number}}")
    r_ref = str(rule.get("ref"))
    rv = ohms(g.nodes[r_ref].value) if r_ref in g.nodes else None
    if not rv or not isinstance(rule.get("amp_ohm"), (int, float)) or rule["amp_ohm"] <= 0:
        raise Uncheckable(f"{ref}: i_max_from_r needs 'ref' (a resistor with a readable value) and a positive 'amp_ohm'")
    return float(rule["amp_ohm"]) / rv, r_ref


def led_amps(g: BoardGraph, b: dict[str, Any], volts: float) -> float:
    """Current of a string of LEDs behind one resistor."""
    from board_graph import parse_range
    rv = ohms(g.nodes[b["r"]].value) if b.get("r") in g.nodes else None
    parts = [r for r in sorted(g.block_members(b)) if r != b.get("r")]
    if not 0.0 < float(b.get("duty", 1.0)) <= 1.0 or any(r not in g.nodes for r in [*parts, *(r for r in b.get("parts") or [] if not re.search(r"[*?\[]", r))]):
        raise Uncheckable(f"led block '{b['name']}': duty must be above 0 and at most 1, and every named part must exist")
    if not rv or not parts or any(g.nodes[r].limits.get("vf_v") is None or g.nodes[r].limits.get("i_max_a") is None for r in parts):
        raise Uncheckable(f"led block '{b['name']}': r needs a value, and every LED vf_v and i_max_a")
    return max(0.0, volts - sum(parse_range(g.nodes[r].limits["vf_v"])[0] for r in parts)) / rv


def is_sink(b: dict[str, Any]) -> bool:
    """True when block b only takes current from its input (nothing continues to an output rail)."""
    from board_graph import LOGIC_BLOCK_TYPES
    bt = b["type"]
    return bt in ("half_bridge", "three_phase_bridge") or bt == "led" or bt in LOGIC_BLOCK_TYPES or (bt in ("load", "switch") and not b.get("out"))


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
        own = g.nodes[t.ref].limits.get("io_v")  # the part makes its own I/O supply, whatever feeds it
        if dom:
            try:
                dnet = g.resolve_net(str(dom))
                dv = _net_voltage_envelope(g, dnet, off_domains)
                if dv is not None and own is not None and role != "open_drain":
                    out.append((0.0, min(float(own), dv[1]), None, r_src))
                elif dv is not None:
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
            if not cn.is_a("R") or not cn.ends:
                continue
            rv = ohms(cn.value)
            if rv is None or rv < 0:
                continue
            for nxt in cn.other_nets(cur):
                if g.is_gnd_net(nxt):
                    continue
                cand = r_acc + rv
                if cand < best.get(nxt, math.inf):
                    best[nxt] = cand
                    frontier.append((nxt, cand, hops + 1))
    return list(best.items())


# ---------------------------------------------------------------------------
# C2: Topology, Pin Direction, Logic Margins, Back-Feed & Block Port Contracts
# ---------------------------------------------------------------------------

def _check_part_wiring(g: BoardGraph, only: set[str] | None, scope: str, add) -> None:
    """Charge-pump capacitors, the gate voltage a FET really gets, supply and air temperature limits of every part."""
    from bg_design import spread, zener_volts
    from board_graph import parse_range
    rail = lambda n: (0.0, 0.0) if g.is_gnd_net(n) else g.nets[n].v_range
    two_pin = lambda net, kind: [(g.nodes[t.ref], g.nodes[t.ref].other_nets(net)[0]) for t in g.nets[net].terminals if g.nodes[t.ref].is_a(kind) and g.nodes[t.ref].ends and g.nodes[t.ref].other_nets(net)]
    for ref, cn in sorted(g.nodes.items()):
        if only is not None and ref not in only:
            continue
        lim = cn.limits
        if lim.get("ta_max") is not None and g.ambient_c and g.ambient_c[1] > float(lim["ta_max"]):
            add("VIOLATION", scope, "ambient-max", f"{ref} is specified up to {float(lim['ta_max']):g} C, the air here reaches {g.ambient_c[1]:g} C")
        feeds = sorted({p.net for p in cn.pins.values() if p.kicad_type.startswith("power_in") and not g.is_gnd_net(p.net)})
        for net in feeds if len(feeds) == 1 else []:  # with several supplies the one limit cannot be tied to a pin
            if cn.is_a("U") and lim.get("v_abs_max") is not None and (vr := rail(net)) and vr[1] > float(lim["v_abs_max"]):
                add("VIOLATION", scope, "supply-overvoltage", f"{ref} is fed from {short(net)} ({vr[1]:g} V), above its {float(lim['v_abs_max']):g} V limit")

        vcp = cn.pin_net(r"VCP\d?|CPOUT")
        # the pump stands on the drain supply of the bridge; that is the highest of these pins when there are several
        motor = max((p.net for p in cn.pins.values() if re.fullmatch(r"VDRAIN|VM\d?|PVDD\d?|VBB\d?", p.fn, re.I) and rail(p.net)), key=lambda n: rail(n)[1], default=None)
        if cn.is_a("U") and vcp and motor:
            top = rail(motor)[1] + float(lim.get("vcp_boost_v") or 10.0)
            for c, far in two_pin(vcp, "C"):
                if not g.is_gnd_net(far):
                    continue
                if lim.get("vcp_boost_v") is None:
                    g.assume(f"{ref}:vcp", f"the charge pump of {ref} runs 10 V above {short(motor)} (limits.vcp_boost_v)")
                rated = c.rated_v()
                text = f"{c.ref} sits between {short(vcp)} and ground and sees about {top:g} V"
                if rated is None or float(rated) < top:
                    add("REVIEW" if rated is None else "VIOLATION", scope, "charge-pump-cap", text + (", rating unknown" if rated is None else f", rated {float(rated):g} V; it belongs between {short(vcp)} and {short(motor)}"))

        gate, src = cn.pin_net(r"G|GATE"), cn.pin_net(r"S\d?|SOURCE")
        if not (cn.is_a("Q") and gate and src and gate != src and (vr := rail(src))):
            continue
        p_type = vr[0] > 0.0  # a source on a supply rail is a P-channel high side; on ground an N-channel low side
        if p_type and (cn.kind == "mosfet_n" or re.search(r"(?<![A-Za-z])N-?CH(?!IP)|NMOS", f"{cn.about} {cn.sym}", re.I)):
            continue  # an N-channel high side needs a charge pump or driver, not a pull-down
        if g.is_gnd_net(gate):
            if p_type and lim.get("vgs_max") is not None and vr[1] > float(lim["vgs_max"]):
                add("VIOLATION", scope, "gate-drive", f"{ref} has its gate on ground and its source at {vr[1]:g} V, limit {float(lim['vgs_max']):g} V")
            continue
        zener = [g.nodes[t.ref] for t in g.nets[gate].terminals if g.nodes[t.ref].is_a("D") and src in g.nodes[t.ref].other_nets(gate)]
        known = [(z, v) for z in zener if (v := zener_volts(z))]
        clamp, clamp_top = min(((v, v * (1.0 + spread(z, g))) for z, v in known), default=(None, None))
        for z, v in known:  # the cathode belongs to the more positive side
            if (k := z.pin_net(r"K|CATHODE")) is not None and k != (src if p_type else gate):
                add("VIOLATION", scope, "gate-clamp-reversed", f"{z.ref} ({z.value}) conducts forward between gate and source of {ref} and holds it at about 0.7 V, so it never turns on")
        pulls = [v for r, far in two_pin(gate, "R") if far == src and (v := ohms(r.value))]
        for r, far in two_pin(gate, "R"):
            if far == src or (r_ser := ohms(r.value)) is None:
                continue
            high = None  # voltage at the far end of the gate resistor while the FET is meant to be on, as (lowest, highest) drive
            for t in g.nets[far].terminals:
                other, ps = g.nodes[t.ref], _pin_spec_for(g.nodes[t.ref], t)
                if p_type and ((other.is_a("Q") and re.fullmatch(r"D\d?|DRAIN|C", t.fn, re.I) and (es := other.pin_net(r"S\d?|SOURCE|E")) and g.is_gnd_net(es)) or ps.get("role") == "open_drain" or t.kicad_type == "open_collector"):
                    high = vr
                elif p_type and g.is_gnd_net(far):
                    high = vr  # always on, as in reverse-polarity protection
                elif not p_type and ps.get("role") in ("cmos_out", "cmos_io"):
                    try:
                        dv = rail(g.resolve_net(str(ps.get("domain"))))
                    except Uncheckable:
                        continue  # the unknown domain is reported with the pin itself
                    own = other.limits.get("io_v")
                    high = dv if own is None or not dv else (min(dv[0], float(own)), min(dv[1], float(own)))
            if high is None:
                continue
            part = 1.0 / (1.0 + r_ser * sum(1.0 / v for v in pulls))
            low, top = high[0] * part, high[1] * part
            if clamp:
                low, top = min(low, clamp), min(top, clamp_top)
            th = parse_range(lim["vgs_th"], f"{ref}.vgs_th")[1] if lim.get("vgs_th") is not None else None
            text = f"{ref} gets {low:.2f} to {top:.2f} V between gate and source through {r.ref}"
            if lim.get("vgs_max") is not None and top > float(lim["vgs_max"]):
                add("REVIEW" if zener and not clamp else "VIOLATION", scope, "gate-drive", f"{text}, limit {float(lim['vgs_max']):g} V" + ("; the diode between gate and source must clamp it" if zener and not clamp else ""))
            if low < (th or 1.0):
                add("VIOLATION", scope, "gate-drive", f"{text}, " + (f"below its {th:g} V threshold" if th else "which turns on no power FET") + "; it stays off")
            elif th is None and low < 2.5:
                add("REVIEW", scope, "gate-drive", f"{text}; compare with its R_DS(on) test voltage (limits.vgs_th)")


def _check_set_points(g: BoardGraph, only: set[str] | None, scope: str, add) -> None:
    """Pins whose meaning is a voltage: comparator and UVLO thresholds, boot straps, and the supply a chip really runs from."""
    from board_graph import parse_range
    rails = {n.name: n.v_range for n in g.nets.values() if n.v_range is not None}
    for ref, cn in sorted(g.nodes.items()):
        if only is not None and ref not in only:
            continue
        supplies = {p.net for p in cn.pins.values() if p.kicad_type.startswith("power_in") and not g.is_gnd_net(p.net)}
        fed = {r for s in supplies for r, ohm in _trace_series_paths(g, s) if r in rails and ohm <= 1000.0}
        for p in cn.pins.values():
            ps = _pin_spec_for(cn, p)
            if not ps:
                continue
            at = f"{ref}.{p.pin} ({p.fn or ps.get('role', '')})"
            try:
                if ps.get("domain") and len(supplies) == 1 and fed and (dom := g.resolve_net(str(ps["domain"]))) not in fed:
                    if cn.limits.get("io_v") is None or (dom in rails and rails[dom][0] > max(rails[x][1] for x in fed)):
                        add("VIOLATION", scope, "domain-supply", f"{at} is described as a {ps['domain']} pin, but {ref} is supplied from {', '.join(sorted(short(x) for x in fed))} (a part with its own I/O regulator needs limits.io_v)")
                if ps.get("trips"):
                    src = g.resolve_net(str(ps["trips"]["net"]))
                    low, high = parse_range(ps["trips"]["range"], f"{at}.trips.range")
                    t_lo, t_hi = parse_range(ps.get("trip_v"), f"{at}.trip_v")
                    others = {n: 0.0 for n in rails if n != src}
                    gain = solve_linear_mna(g, {**others, src: 1.0}, buttons_open=True)[0].get(p.net)
                    lift = [solve_linear_mna(g, {n: 0.0 if n == src else v[k] for n, v in rails.items()}, buttons_open=True)[0].get(p.net) or 0.0 for k in (0, 1)]  # from a second rail (hysteresis, bias)
                    if not gain or gain <= 0:
                        raise Uncheckable(f"no resistor divider from {short(src)} to {short(p.net)}")
                    if (r_tol := g.spec.get("r_tol")) is None:
                        r_tol = g.assume("r-tol-1pct", "resistors are 1 % parts unless r_tol is given") or 0.01
                    tol = float(r_tol) * 2.0 * (1.0 - gain)
                    v1, v2 = (t_lo - lift[1]) / gain * (1.0 - tol), (t_hi - lift[0]) / gain * (1.0 + tol)
                    add("VIOLATION" if v1 < low or v2 > high else "INFO", scope, "trip-point", f"{at} trips when {short(src)} is between {v1:.1f} and {v2:.1f} V (wanted {low:g} to {high:g} V)")
                if ps.get("strap") is not None and ps["strap"] not in ("high", "low"):
                    add("UNCHECKABLE", scope, "strap", f"{at}: strap must be \"high\" or \"low\", not {ps['strap']!r}")
                elif ps.get("strap"):
                    fam = _logic_thresholds(g, ps.get("logic")) or {}
                    hi_v, lo_v = (solve_linear_mna(g, {n: v[k] for n, v in rails.items()}, buttons_open=True)[0].get(p.net) for k in (1, 0))
                    if any(re.match(r"(SW|BTN|S|K)\d", t.ref) for r, _ in _trace_series_paths(g, p.net) for t in g.nets[r].terminals):
                        g.assume("buttons-open", "no push button is pressed while the board starts")
                    if any(g.nodes[t.ref].is_a("J") for r, _ in _trace_series_paths(g, p.net) if r not in rails and not g.is_gnd_net(r) for t in g.nets[r].terminals):
                        g.assume("connectors-open", "nothing plugged into a connector drives a strap pin while the board starts")
                    need = fam.get("vih_min" if ps["strap"] == "high" else "vil_max")
                    if hi_v is None or need is None:
                        add("MISSING", scope, "strap", f"{at} must be {ps['strap']} at power-up, but " + ("no resistor defines its level" if hi_v is None else "its 'logic' thresholds are not given"))
                    elif (lo_v < float(need)) if ps["strap"] == "high" else (hi_v > float(need)):
                        add("VIOLATION", scope, "strap", f"{at} must be {ps['strap']} at power-up and sits at {lo_v:.2f} to {hi_v:.2f} V")
            except (Uncheckable, KeyError, TypeError) as exc:
                add("UNCHECKABLE", scope, "set-point", f"{at}: {exc}")


def check_c2_interface(g: BoardGraph, target_block: str | None = None) -> CheckSummary:
    from board_graph import Finding, _summarize, note_if_nothing_checked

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
        settled = {n.name for n in g.nets.values() if n.reset_given}  # C8 calculates these
        for lv, rule, ref, txt in sorted(set(all_rules(nl, [], rails_map, settled))):
            if allowed_refs is not None and ref not in allowed_refs and ref not in {short(n) for n in (allowed_nets or set())}:
                continue
            add(lv, scope, f"sch-{rule}", f"{ref}: {txt}")
    except Uncheckable as exc:
        add("UNCHECKABLE", "board", "sch-rules", str(exc))

    # 2. Pin-level direction conflicts (multi-driver push-pull contention) & undriven inputs
    checked_pins = 0
    kinds: dict[str, set[str]] = {}

    def dumb(ref: str) -> bool:
        """A symbol that calls every signal pin an input says nothing about inputs."""
        if ref not in kinds:
            pins = g.nodes[ref].pins.values()
            kinds[ref] = {p.kicad_type.split("+")[0] for p in pins if not p.kicad_type.startswith(("power", "no_connect"))} if len(pins) >= 12 else {"-"}
        return kinds[ref] <= {"input", "passive"}

    for nname, nn in sorted(g.nets.items()):
        if allowed_nets is not None and nname not in allowed_nets:
            continue
        if nn.is_gnd or nname.lower().startswith("unconnected"):
            continue
        push_pull_drivers: list[str] = []
        any_drivers: list[str] = []
        strict_inputs: list[str] = []
        has_passive = unknown = False
        on_cap = any(g.nodes[t.ref].is_a("C") for t in nn.terminals)
        coupled = any(g.nodes[t.ref].is_a("C") and not any(g.is_gnd_net(x) for x in g.nodes[t.ref].other_nets(nname)) for t in nn.terminals)  # a signal comes through the capacitor
        for t in nn.terminals:
            cn = g.nodes[t.ref]
            ps = _pin_spec_for(cn, t)
            role = ps.get("role", "")
            if ps:
                checked_pins += 1
            if not role and cn.is_a("U") and t.kicad_type.lower() in ("passive", "unspecified", "") and not dumb(t.ref) and not re.search(r"\bESD\b|\bTVS\b|USBLC|SRV05|TPD\dE|PRTR", f"{cn.value} {cn.about}", re.I):
                unknown = True  # an optocoupler or a symbol without pin types may be the driver
            if not cn.is_a("(U|C|TP|D|Q)"):  # a resistor, plug, button, crystal, coil, or a part of unknown kind may set the level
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
                elif kt == "input" and not cn.is_a("D") and not (on_cap and (coupled or CAP_ONLY_PIN_RE.fullmatch(t.fn) or re.fullmatch(r"IN[LR][-+NP]?", t.fn) or "RST" in t.fn.upper() and re.match(r"(STM32|GD32|CH32|AT32|APM32|N32)", cn.value, re.I) or re.search(r"BP$|VMID|VCM|VR[PN]$|REF", t.fn))) and not PORT_PIN.match(t.fn) and not dumb(t.ref):
                    strict_inputs.append(f"{t.ref}.{t.pin}({t.fn or kt})")

        if len(push_pull_drivers) >= 2:
            # Two power_out pins of the same IC (parallel pins) are fine; distinct refs are a conflict
            distinct_refs = {d.split(".")[0] for d in push_pull_drivers}
            if len(distinct_refs) >= 2:
                add("VIOLATION", scope, "multi-driver",
                    f"net {nn.short_name} has {len(distinct_refs)} push-pull drivers: {', '.join(push_pull_drivers[:4])}")
        if strict_inputs and len(nn.terminals) > 1 and not any_drivers and not has_passive and not nn.is_supply and nn.v_range is None:
            add("REVIEW" if unknown else "VIOLATION", scope, "undriven-input",
                f"net {nn.short_name} feeds input(s) {', '.join(strict_inputs[:4])} with no driver, pull resistor, or supply" + (", unless a pin that its symbol calls passive drives it" if unknown else ""))

    # 3. Logic threshold margins & Pin absolute-max / ESD clamp / Back-feed (including powered-off rails!)
    power_states: set[str] = {nn.powered_when for nn in g.nets.values() if nn.powered_when}
    # Scenarios: normal (nothing off), plus each non-"always" power state turned off individually
    scenarios: list[tuple[str, set[str]]] = [("normal", set())]
    for pw in sorted(power_states):
        if pw != "always":
            scenarios.append((f"{pw}=OFF", {pw}))

    leaks: dict[tuple[str, str], list[tuple]] = {}
    thevenin_cache: dict[tuple, tuple[float, float] | None] = {}

    def thevenin(net: str, drv: str, volts: float, off: set[str]) -> tuple[float, float] | None:
        """Open-circuit voltage and source resistance of a pin that only resistors connect to the rest (any divider or filter)."""
        key = (net, drv, volts, tuple(sorted(off)))
        if key not in thevenin_cache:
            fixed = {n.name: 0.0 if n.powered_when in off else n.v_range[1] for n in g.nets.values() if n.v_range is not None and n.name != net}
            fixed[drv] = volts
            open_v = solve_linear_mna(g, fixed)[0].get(net)
            probe = solve_linear_mna(g, fixed, inject_a={net: 1e-3})[0].get(net)
            thevenin_cache[key] = None if open_v is None or probe is None or net in fixed else (open_v, (probe - open_v) / 1e-3)
        return thevenin_cache[key]

    logic_pairs_checked = 0
    lonely_receivers: list[str] = []
    backfeed_pins_checked = 0
    trusted: set[str] = set()  # pins whose 5 V tolerance only the file claims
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
                pairs_before = logic_pairs_checked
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
                            pulls = {
                                x for r_net in {drv_net, nname}
                                for term in g.nets[r_net].terminals
                                if g.nodes[term.ref].is_a("R") and g.nodes[term.ref].ends
                                for x in g.nodes[term.ref].other_nets(r_net)
                                if not g.is_gnd_net(x) and x not in (drv_net, nname)
                            }
                            pu_rails = [x for x in pulls if _net_voltage_envelope(g, x) is not None]
                            if pu_rails:
                                voh = min(_net_voltage_envelope(g, x)[0] for x in pu_rails)
                            elif inner := [p for p in (ps_rx, ps_tx) if p.get("internal_pull_up")]:  # inside the chip it goes to that pin's own supply
                                try:
                                    rng = _net_voltage_envelope(g, g.resolve_net(str(inner[0].get("domain"))))
                                except Uncheckable:
                                    rng = None
                                voh = rng[0] if rng else None
                                if voh is None:
                                    add("MISSING", scope, "pull-up-voltage", f"{nn.short_name}: give the domain of the pin with internal_pull_up")
                            elif ps_rx.get("external_pull_up") or ps_tx.get("external_pull_up"):
                                voh = None
                            else:
                                voh = None
                                key = (nname, "", "pull-up")
                                if key not in seen_pin_issues:
                                    seen_pin_issues.add(key)
                                    if pulls:
                                        add("MISSING", scope, "pull-up-voltage", f"{nn.short_name}: pull-up goes to {', '.join(sorted(short(x) for x in pulls))}, whose voltage is not given")
                                    else:
                                        outside = any(g.nodes[t.ref].is_a("J") for t in nn.terminals)  # the pull-up may sit on the other board
                                        add("MISSING" if outside else "VIOLATION", scope, "open-drain-no-pull-up",
                                            f"{t_tx.ref}.{t_tx.pin} can only pull {nn.short_name} low and nothing on this board pulls it high (set internal_pull_up or external_pull_up where one exists)")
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

                if logic_pairs_checked == pairs_before and rx_role in ("cmos_in", "en"):
                    lonely_receivers.append(f"{t_rx.ref}.{t_rx.pin}")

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
                    if cn_c.is_a("C") and cn_c.ends and any(g.is_gnd_net(x) for x in cn_c.other_nets(nname)):
                        if cv := parse_si(cn_c.value, "F"):
                            c_shunt_pf += cv * 1e12
                c_tot_f = (c_in_pf + c_bus_pf + c_shunt_pf) * 1e-12
                if rx_role == "open_drain" or (rx_fam and rx_fam.get("open_drain")):
                    pu_vals = [
                        v for term in nn.terminals
                        if g.nodes[term.ref].is_a("R") and g.nodes[term.ref].ends
                        for x in g.nodes[term.ref].other_nets(nname)
                        if not g.is_gnd_net(x) and _net_voltage_envelope(g, x) is not None
                        and (v := ohms(g.nodes[term.ref].value)) is not None and v > 0
                    ]
                    if not pu_vals:
                        add("MISSING", scope, "rise-time-data", f"{t_rx.ref}.{t_rx.pin} on {nn.short_name}: max_rise_ns is set but no pull-up with a known value and rail was found")
                    else:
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
                    if not r_paths:
                        add("MISSING", scope, "rise-time-data", f"{t_rx.ref}.{t_rx.pin} on {nn.short_name}: max_rise_ns is set but no driver with a series or source resistance was found")
                    else:
                        r_eff = max(r_paths)
                        tr_ns = 2.2 * r_eff * c_tot_f * 1e9
                        if tr_ns > float(max_rise_ns):
                            add("VIOLATION", scope, "rc-rise-time",
                                f"{t_rx.ref}.{t_rx.pin} on {nn.short_name}: RC rise time {tr_ns:.0f} ns (R={r_eff:g} ohm, C={c_tot_f * 1e12:.0f} pF) > {float(max_rise_ns):g} ns")

            # 3c) Pin absolute-max & ESD clamp / back-feed current across all power scenarios
            dom_name = ps_rx.get("domain")
            v_abs_max = ps_rx.get("v_abs_max")
            v_abs_min = ps_rx.get("v_abs_min")
            five_v_tol = bool(ps_rx.get("five_v_tolerant", False))
            if five_v_tol:
                trusted.add(f"{t_rx.ref}.{t_rx.pin}")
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

            drives = rx_role in ("cmos_out", "analog_out", "power_out", "gate_drv", "cmos_io")
            if not drives and not any(_net_drivers_voltage(g, dn, (t_rx.ref, t_rx.pin)) for dn, _ in reachable):
                add("MISSING", scope, "pin-voltage-unknown", f"{t_rx.ref}.{t_rx.pin} on {nn.short_name}: its limit was given, but no driver or v_range says what voltage reaches it")
                continue

            for scen_name, off_set in scenarios:
                # Find worst driving voltage reaching t_rx from OTHER pins/rails through series paths (+ connector r_source_ohm)
                for drv_net, r_ser in reachable:
                    for v_lo, v_hi, src_dom, r_src in _net_drivers_voltage(g, drv_net, (t_rx.ref, t_rx.pin), off_set):
                        r_tot = r_ser + r_src
                        # Resistors from this net to GND make a divider: use its open-circuit voltage and source resistance
                        net_th = thevenin(nname, drv_net, v_hi, off_set) if r_ser > 0 and drv_net != nname else None
                        if net_th is not None:
                            k = net_th[0] / v_hi if v_hi else 1.0
                            v_lo, v_hi, r_tot = v_lo * k, net_th[0], net_th[1] + r_src
                        down = [x for t in nn.terminals if g.nodes[t.ref].is_a("R") and any(g.is_gnd_net(n) for n in g.nodes[t.ref].other_nets(nname))
                                and (x := ohms(g.nodes[t.ref].value))] if r_tot > 0 and net_th is None else []
                        if down:
                            r_low = 1.0 / sum(1.0 / x for x in down)
                            k = r_low / (r_low + r_tot)
                            v_lo, v_hi, r_tot = v_lo * k, v_hi * k, r_tot * k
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
                            allowed = ps_rx.get("clamp_max_ma") is not None
                            if r_tot <= 1.0 or i_ma > clamp_max_ma or (scen_name == "normal" and not allowed):
                                over = f"> {clamp_max_ma:g} mA limit" if i_ma > clamp_max_ma else "through its protection diode in normal operation (give clamp_max_ma if the datasheet allows it)"
                                add("VIOLATION", scope, tag,
                                    f"{t_rx.ref}.{t_rx.pin} ({t_rx.fn or rx_role}) on {nn.short_name} [{scen_name}]: "
                                    f"driven up to {v_hi:g} V (via {short(drv_net)}, R_series={r_tot:g} ohm) vs clamp/max {eff_clamp:g} V "
                                    f"-> {i_ma:.{1 if i_ma >= 1 else 2}f} mA {over}")
                            else:
                                leaks.setdefault((nn.short_name, scen_name), []).append((f"{t_rx.ref}.{t_rx.pin}", v_hi, eff_clamp, r_tot, i_ma, clamp_max_ma))

    # 4. Block Port Contract Verification (producer <-> consumer compatibility across shared nets)
    ports_by_net: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for b in g.blocks:
        for port in b.get("ports") or []:
            if not isinstance(port, dict) or not port.get("net"):
                continue
            try:
                rn = g.resolve_net(str(port["net"]))
            except Uncheckable as exc:
                if target_block is None or b["name"] == target_block:
                    add("UNCHECKABLE", b["name"], "port-net", str(exc))
                continue
            ports_by_net[rn].append((b["name"], port))

    # A port range is a claim about a net: an input must accept all of it, an output must stay inside it
    for rn, entries in sorted(ports_by_net.items()):
        decl = g.nets[rn].v_range
        for bn, p in entries:
            if decl is None or p.get("v_range") is None or (target_block is not None and bn != target_block):
                continue
            lo, hi = float(p["v_range"][0]), float(p["v_range"][-1])
            if p.get("dir") == "in" and (decl[0] < lo - 1e-6 or decl[1] > hi + 1e-6):
                add("VIOLATION", bn, "port-net-mismatch", f"{short(rn)} is [{decl[0]:g}, {decl[1]:g}] V, outside the [{lo:g}, {hi:g}] V input contract")
            elif p.get("dir") == "out" and (lo < decl[0] - 1e-6 or hi > decl[1] + 1e-6):
                add("VIOLATION", bn, "port-net-mismatch", f"output contract [{lo:g}, {hi:g}] V leaves the [{decl[0]:g}, {decl[1]:g}] V declared for {short(rn)}")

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

    for (net_s, scen), rows in leaks.items():
        pins_s, v_hi, clamp, r_tot, i_ma, allow = ", ".join(r[0] for r in rows), *max(rows, key=lambda r: r[4])[1:]
        add("REVIEW", scope, "clamped-current-limited", f"{pins_s} on {net_s} [{scen}]: {v_hi:g} V > {clamp:g} V limited by {r_tot:g} ohm to {i_ma:.2f} mA (<= {allow:g} mA); verify ESD clamp rating & back-powering")
    _check_set_points(g, allowed_refs, scope, add)
    _check_part_wiring(g, allowed_refs, scope, add)
    if trusted:
        g.assume("five-v-tolerant", f"{', '.join(sorted(trusted)[:12])} take more than their supply because 'five_v_tolerant' says so; quote the pin table for each in the ledger (STM32: FT, not TT)")
    if lonely_receivers:
        add("REVIEW", scope, "logic-no-driver", f"{len(lonely_receivers)} logic input(s) have a family but no driver with one, so no margin was calculated: {', '.join(lonely_receivers[:6])}")
    if checked_pins == 0 and port_links_checked == 0:
        note_if_nothing_checked(g, add, "c2", "no pin_specs and no connected ports: only the netlist rules ran")
    signal_pins = sum(1 for cn in g.nodes.values() if cn.is_a("U") for p in cn.pins.values()
                      if not g.is_gnd_net(p.net) and not p.kicad_type.startswith("power") and not p.net.lower().startswith("unconnected"))
    cov = (
        f"pin_specs={checked_pins} (the board has {signal_pins} connected IC signal pins), logic_pairs={logic_pairs_checked}, "
        f"clamped_pins={backfeed_pins_checked}, port_links={port_links_checked}, "
        f"power_scenarios={len(scenarios)}"
    )
    return _summarize("c2_interface", "C2 Topology, Pin Interface, Logic & Back-Feed", findings, cov)


# ---------------------------------------------------------------------------
# C3: Unified KCL/KVL Solver (Linear MNA + Whole-Board Power Flow + Energy Balance)
# ---------------------------------------------------------------------------

CHIP_SIZE = r"(?<!\d)(01005|0201|0402|0603|0805|1206|1210|2010|2512)(?!\d|Metric)"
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
    inject_a: dict[str, float] | None = None,
    buttons_open: bool = False,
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
        if cn.is_a("R") and set(cn.pins) == {"1", "2", "3", "4"} and len({p.net for p in cn.pins.values()}) == 4 and (rv := ohms(cn.value)) and rv < 1.0:
            net = {k: p.net for k, p in cn.pins.items()}  # four-terminal shunt as in KiCad's R_Shunt: current enters 1 and leaves 4, 2 and 3 only sense
            main = [k for k, p in cn.pins.items() if re.match(r"[IFC]\d?[+-]?$|[IF]_", p.fn, re.I)]  # other symbols name them I+ and I-
            a, z = main if len(main) == 2 else ("1", "4")
            sense = [k for k in ("1", "2", "3", "4") if k not in (a, z)]
            near_a, near_z = sense if not re.search(r"-", cn.pins[sense[0]].fn) else sense[::-1]
            if "-" in cn.pins[a].fn:
                a, z = z, a
            resistors += [(ref, net[a], net[z], rv), (f"{ref}.{near_a}", net[a], net[near_a], 1e-3), (f"{ref}.{near_z}", net[z], net[near_z], 1e-3)]
            continue
        if not cn.is_a("R") or not cn.ends:
            continue
        rv = overrides.get(ref, ohms(cn.value))
        if rv is None or rv < 0 or math.isinf(rv):
            continue
        ends = cn.ends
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
            if cn.is_a("R") or cn.is_a("C") or cn.is_a("TP") or (buttons_open and (cn.is_a("J") or (re.match(r"(SW|BTN|S|K)\d", cn.ref) and len(cn.pins) <= 4))):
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
            rhs[iu] += (inject_a or {}).get(u, 0.0)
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


# Pins that are meant to see nothing but a capacitor, although many symbols call them inputs
CAP_ONLY_PIN_RE = re.compile(r"C?B(OO)?ST\d?|C?BOOT\d?|CB|BS|TR/SS|SS(/TR)?|C?SS|CT|C?COMP\d?|V?CAP\d?|V?CP\d?[PN]?|VREF|REF|BYP(ASS)?|NR(/SS)?|VREG|INTVCC|VCC|REG\d*", re.I)


def same_moment_dv(g: BoardGraph, net_a: str, net_b: str) -> float | None:
    """Largest |V(a) - V(b)| at one input corner, for nets that move together; None when they can drift apart on their own.

    Two rails move together when fuses, diodes, switches, or filters lead both back to one net, or when one of them is only
    defined by resistors. Two declared rails from different sources or regulators do not.
    """
    corners = (getattr(g, "solution", {}) or {}).get("corners") or {}
    seen = [c["mna_volts"] for c in corners.values() if net_a in c["mna_volts"] and net_b in c["mna_volts"]]
    if (ridden := g.ride_dv(net_a, net_b)) is not None:  # what the circuit really does counts when it is worse than what the file says
        return max([ridden] + [abs(v[net_a] - v[net_b]) for v in seen])
    if not seen:
        return None
    makers = g.solution.get("makers", {})

    def root(net: str) -> str:
        for _ in range(len(makers) + 1):
            b = makers.get(net)
            if not b or b["type"] not in ("series", "filter", "switch"):
                break
            net = g.resolve_net(str(b["in"]))
        return net

    if g.nets[net_a].v_range and g.nets[net_b].v_range and root(net_a) != root(net_b):
        return None
    return max(abs(v[net_a] - v[net_b]) for v in seen)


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
    if "rds_ls_mohm" in lack and role == "buck" and any(b.get("ic") == ref and g.freewheel(b) for b in g.blocks):
        lack.remove("rds_ls_mohm")  # a diode takes the place of the lower transistor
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
    if p.get("efficiency"):
        eff = float(p["efficiency"])
        g.assume(f"{ic}:efficiency", f"{ic}: efficiency {eff:g} holds at this input voltage and load")
        ic_loss = max(0.0, vout * i_out * (1.0 / eff - 1.0) - i_out * i_out * dcr_ohm)
        return ic_loss, i_out * i_out * dcr_ohm
    if rds_scale is not None:
        hot = rds_scale
    else:
        hot = 1.0 if p.get("rds_is_hot") else 1.6
        if hot > 1.0:
            g.assume("rds-hot-1.6x", "R_DS(on) rises 1.6x from 25 C to hot (refined by C6 electro-thermal loop)")
    t_sw = float(p.get("t_sw_ns") or 20.0)
    if p.get("t_sw_ns") is None:
        g.assume(f"{ic}:t-sw-20ns", f"{ic}: 20 ns switching transition (t_sw_ns) and 30 ns dead time per edge")
    c_sw = float(p.get("c_sw_pf") or 270.0)
    if p.get("c_sw_pf") is None:
        g.assume(f"{ic}:c-sw-270pf", f"{ic}: 270 pF equivalent switch-node capacitance (c_sw_pf)")
    f_hz = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")[1] * 1e3
    free = g.freewheel(b) if p.get("rds_ls_mohm") is None else None
    if p.get("rds_ls_mohm") is None and not free:
        raise Uncheckable(f"{ic}: missing rds_ls_mohm")
    vf = float(g.nodes[free].limits.get("vf_v") or p.get("diode_vf_v") or 0.5) if free else 0.0
    if free and not p.get("diode_vf_v") and not g.nodes[free].limits.get("vf_v"):
        g.assume(f"{free}:diode-0.5v", f"{free}: drops 0.5 V (vf_v)")
    diode_w = vf * i_out * (1.0 - duty)
    cond = i_out * i_out * (duty * float(p["rds_hs_mohm"]) + (1.0 - duty) * float(p.get("rds_ls_mohm") or 0.0)) / 1e3 * hot
    sw = 0.5 * vin * i_out * t_sw * 1e-9 * f_hz + 0.8 * i_out * 60e-9 * f_hz + c_sw * 1e-12 * vin * vin * f_hz
    iq_w = vin * float(p.get("iq_ma") or 1.0) / 1e3
    g.assume("buck-loss-margin", "estimated buck IC loss carries a 25% margin; supply datasheet 'efficiency' to override")
    return 1.25 * (cond + sw + iq_w), i_out * i_out * dcr_ohm + diode_w  # the diode heats itself, not the chip


def _boost_loss_w(
    g: BoardGraph,
    b: dict[str, Any],
    i_out: float,
    vin: float,
    vout: float,
    rds_scale: float | None = None,
    _refined: float | None = None,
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
    i_l = i_out / max(1.0 - duty, 1e-3) / float(p.get("efficiency") or 1.0)
    if p.get("efficiency"):
        eff = float(p["efficiency"])
        g.assume(f"{ic}:efficiency", f"{ic}: efficiency {eff:g} holds at this operating point")
        total = vout * i_out * (1.0 / eff - 1.0)
        l_loss = i_l * i_l * dcr_ohm
        return max(0.0, total - l_loss), l_loss, i_l
    hot = rds_scale if rds_scale is not None else (1.0 if p.get("rds_is_hot") else 1.6)
    if rds_scale is None and not p.get("rds_is_hot"):
        g.assume("rds-hot-1.6x", "R_DS(on) rises 1.6x from 25 C to hot (refined by C6 electro-thermal loop)")
    if p.get("t_sw_ns") is None:
        g.assume(f"{ic}:t-sw-20ns", f"{ic}: 20 ns switching transition (t_sw_ns)")
    if not p.get("rds_hs_mohm") and p.get("diode_vf_v") is None:
        g.assume(f"{ic}:diode-0.5v", f"{ic}: output diode drops 0.5 V (diode_vf_v, or rds_hs_mohm for a synchronous part)")
    f_hz = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")[1] * 1e3
    t_sw = float(p.get("t_sw_ns") or 20.0)
    for _ in range(4 if _refined is None else 0):  # the coil carries the losses too; feed them back until they settle
        ic_w, l_w, _ = _boost_loss_w(g, b, i_out, vin, vout, rds_scale, i_l)
        i_l = (vout * i_out + ic_w + l_w) / vin
    i_l = i_l if _refined is None else _refined
    cond_ls = i_l * i_l * duty * float(p["rds_ls_mohm"]) / 1e3 * hot
    if p.get("rds_hs_mohm"):
        cond_hs = i_l * i_l * (1.0 - duty) * float(p["rds_hs_mohm"]) / 1e3 * hot
    else:
        vf_diode = float(p.get("diode_vf_v") or 0.5)
        cond_hs = vf_diode * i_out
    sw = 0.5 * vout * i_l * t_sw * 1e-9 * f_hz
    iq_w = vin * float(p.get("iq_ma") or 1.0) / 1e3
    return 1.25 * (cond_ls + cond_hs + sw + iq_w), i_l * i_l * dcr_ohm, i_l


def gate_times_ns(g: BoardGraph, b: dict[str, Any], ref: str) -> tuple[float, float]:
    """Switching times of a bridge FET: the datasheet values, or longer when the fitted gate resistor slows it down."""
    p = g.nodes[ref].limits
    t_on, t_off = float(p["t_on_ns"]), float(p["t_off_ns"])
    cn = g.nodes[ref]
    paths = []
    for gate in sorted({q.net for q in cn.pins.values() if re.fullmatch(r"G\d?|GATE\d?|G[HL]\d?", q.fn, re.I)}):
        rs = [v for t in g.nets[gate].terminals if g.nodes[t.ref].is_a("R") and g.nodes[t.ref].ends
              and not any(g.is_gnd_net(x) or x in {q.net for q in cn.pins.values() if q.net != gate} for x in g.nodes[t.ref].other_nets(gate)) and (v := ohms(g.nodes[t.ref].value))]
        if rs:
            paths.append(1.0 / sum(1.0 / v for v in rs))
    if not paths or p.get("qg_nc") is None:
        return t_on, t_off
    drive = float(b.get("vgs_drive_v") or 10.0)
    plateau = float(p.get("v_plateau_v") or min(4.5, 0.5 * drive))
    q_sw = float(p.get("qsw_nc") or 0.35 * float(p["qg_nc"]))
    if p.get("qsw_nc") is None or p.get("v_plateau_v") is None or b.get("vgs_drive_v") is None:
        g.assume(f"{ref}:gate-charge", f"{ref}: switching charge {q_sw:.3g} nC at a {plateau:g} V plateau with {drive:g} V drive (qsw_nc, v_plateau_v, vgs_drive_v)")
    if drive <= plateau:
        raise Uncheckable(f"{ref}: {drive:g} V gate drive never passes its {plateau:g} V plateau, so it does not switch on")
    return max(t_on, max(paths) * q_sw / (drive - plateau)), max(t_off, max(paths) * q_sw / plateau)


def _fet_bridge_loss_w(g: BoardGraph, b: dict[str, Any], ref: str, vin_hi: float, rds_scale: float = 1.0) -> float:
    """Full switching MOSFET loss: conduction + VI crossover + body-diode dead-time + Q_rr + C_oss."""
    role = b["type"]
    p = _node_limits(g, ref, role)
    i_rms = float(b["current_a"])
    f_hz = float(b["fsw_khz"]) * 1e3
    # Stall / 100% duty conservative bound by default; sinusoidal 3-phase shares I_rms^2 / 2 per switch if stall_worst_case=False
    share = 1.0 if b.get("stall_worst_case", True) else 0.5
    cond = (i_rms * i_rms * share) * (float(p["rds_hot_mohm"]) / 1e3) * rds_scale
    t_on, t_off = gate_times_ns(g, b, ref)
    sw = 0.5 * vin_hi * i_rms * (t_on + t_off) * 1e-9 * f_hz
    # Optional full power-electronics terms: dead-time body diode, reverse recovery Q_rr, output capacitance C_oss
    t_dead_ns = float(b.get("t_dead_ns") or p.get("t_dead_ns") or 0.0)
    vsd_v = float(p.get("vsd_v") or 0.9)
    dead = 2.0 * vsd_v * i_rms * t_dead_ns * 1e-9 * f_hz if t_dead_ns > 0 else 0.0
    qrr_nc = float(p.get("qrr_nc") or 0.0)
    qrr_w = qrr_nc * 1e-9 * vin_hi * f_hz if qrr_nc > 0 else 0.0
    coss_pf = float(p.get("coss_pf") or 0.0)
    coss_w = 0.5 * coss_pf * 1e-12 * vin_hi * vin_hi * f_hz if coss_pf > 0 else 0.0
    if t_dead_ns == 0 and qrr_nc == 0 and coss_pf == 0:
        g.assume(f"{b['name']}:bridge-loss-terms", f"{b['name']}: bridge loss excludes dead-time, Q_rr, and C_oss (supply t_dead_ns, qrr_nc, coss_pf for full physics)")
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
    from_pin = g.pin_feeds()  # lit at the highest level of the pin in both corners
    feeds |= from_pin
    makers: dict[str, dict[str, Any]] = {}
    for b in g.blocks:
        if b.get("out") and b["type"] in ("buck", "boost", "buck_boost", "linear", "series", "filter", "switch"):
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
                if not b.get("in") or b["type"] in NO_DRAW:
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
        if bt in NO_DRAW:
            return 0.0
        if bt == "led":
            return led_amps(g, b, _block_v_range(g, str(b["in"]))[1]) * (1.0 if peak else float(b.get("duty", 1.0)))
        if is_sink(b):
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
        if bt == "buck_boost":
            lo, vout = _block_v_range(g, str(b["in"]))[0], _block_v_range(g, str(b["out"]))
            return (vout[1] * i + buck_boost_point(g, b, i, lo, sum(vout) / 2, rds_map)["total"]) / lo
        iq = float((g.nodes[b["ic"]].limits.get("iq_ma") if b.get("ic") in g.nodes else 0) or 0) / 1e3
        return i + iq

    for fnet in feeds:
        load_on(fnet, False)
        load_on(fnet, True)

    def reachable_out(b: dict[str, Any], v_in: float, i: float) -> float:
        """Regulated output voltage, but never more than this input can give (drop-out instead of a made-up rail)."""
        nominal = sum(_block_v_range(g, str(b["out"]))) / 2
        p = g.nodes[b["ic"]].limits if b.get("ic") in g.nodes else {}
        if b["type"] == "linear" and p.get("vdo_v") is not None:
            drop = float(p["vdo_v"]) * (min(1.0, i / float(p["iout_max"])) if p.get("cmos_pass") and p.get("iout_max") else 1.0)
            return max(0.0, min(nominal, v_in - drop))
        if b["type"] == "buck":
            coil = g.coil_of(b)
            r_mohm = float(p.get("rds_hs_mohm") or 0.0) + (float(g.nodes[coil[0]].limits.get("dcr_mohm") or 0.0) if coil else 0.0)
            return max(0.0, min(nominal, v_in - i * r_mohm / 1e3))
        return nominal

    def copper_ohm(out_net: str, in_net: str) -> float:
        nets = [out_net] + ([in_net] if in_net in feeds else [])
        return sum(float(g.nets[n].parasitics.get("r_mohm_total") or 0.0) for n in nets) / 1e3 if include_copper_parasitics else 0.0

    corners: dict[int, dict[str, Any]] = {}
    for corner in (0, 1):
        volts: dict[str, float] = {}
        for fnet in feeds:
            if supply_override and fnet in supply_override:
                volts[fnet] = supply_override[fnet]
            else:
                volts[fnet] = _block_v_range(g, fnet)[1 if fnet in from_pin else corner]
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
                i = max(amps[net], float(b.get("current_a") or 0.0))
                if bt in ("buck", "boost", "buck_boost", "linear"):
                    src = g.resolve_net(str(b["in"]))
                    drop = amps[src] * float(g.nets[src].parasitics.get("r_mohm_total") or 0.0) / 1e3 if include_copper_parasitics and src in feeds else 0.0
                    volts[net] = reachable_out(b, volts.get(src, _block_v_range(g, src)[corner]) - drop, i)
                else:
                    pref = b.get("part") or b.get("l") or ""
                    p = g.nodes[pref].limits if pref in g.nodes else {}
                    r_key = {"filter": "dcr_mohm", "switch": "rds_hot_mohm"}.get(bt, "r_mohm")
                    r_ohm = float(p.get(r_key) or 0.0) / 1e3 * (rds_map.get(pref, 1.0) if bt == "switch" else 1.0) / max(1, len(g.twins(b)))
                    vf = float(p.get("vf_v") or 0.0)
                    in_net = g.resolve_net(str(b["in"]))
                    v_in = volts.get(in_net, _block_v_range(g, in_net)[corner])
                    volts[net] = v_in - vf - i * (r_ohm + copper_ohm(net, in_net))

            fresh: dict[str, float] = defaultdict(float)
            loss_by_block = {}
            ic_loss_by_ref = {}
            useful = 0.0
            copper_loss_w = 0.0

            for b in g.blocks:
                bt = b["type"]
                if not b.get("in") or bt in NO_DRAW:
                    continue
                in_net = g.resolve_net(str(b["in"]))
                vin = volts.get(in_net, _block_v_range(g, in_net)[corner])
                if vin <= 0:
                    raise Uncheckable(f"working point collapsed: {short(in_net)} <= 0 V at corner {corner}")
                if is_sink(b) or not b.get("out"):
                    dr = block_drawn(b, False)
                    fresh[in_net] += dr
                    b_loss = 0.0
                    if bt in ("half_bridge", "three_phase_bridge") and b.get("fsw_khz") and b.get("current_a"):
                        # One entry per die. A dual FET holds both dies of its leg, so its package gets the loss of the leg
                        dies = [b["high"], b["low"]] if bt == "half_bridge" else [*(b.get("high_fets") or []), *(b.get("low_fets") or [])]
                        per_die = [_fet_bridge_loss_w(g, b, r, vin, rds_map.get(r, 1.0)) for r in dies]
                        # Stalled, one FET of each leg conducts all the time; with a sine both share it and each already has its half
                        half_cond = [0.0 if b.get("stall_worst_case", True) else 0.5 * float(b["current_a"]) ** 2 * float(g.nodes[r].limits["rds_hot_mohm"]) / 1e3 * rds_map.get(r, 1.0) for r in dies]
                        b_loss = (sum(per_die) + sum(half_cond)) / 2.0
                        legs = len(dies) // 2
                        for k in range(legs):
                            hi_r, lo_r = dies[k], dies[k + legs]
                            leg = (per_die[k] + per_die[k + legs] + half_cond[k] + half_cond[k + legs]) / 2.0
                            ic_loss_by_ref.update({hi_r: leg} if hi_r == lo_r else {hi_r: per_die[k], lo_r: per_die[k + legs]})
                    elif bt == "switch":
                        p = _node_limits(g, b["part"], "switch")
                        b_loss = dr * dr * (float(p["rds_hot_mohm"]) / 1e3) * rds_map.get(b["part"], 1.0) / len(g.twins(b))
                        ic_loss_by_ref.update(g.split_heat(b, b_loss))
                    if b_loss > vin * dr + 1e-9 and dr > 0:
                        raise Uncheckable(f"operating-point-mismatch: '{b['name']}' would lose {b_loss:.1f} W but takes only {vin * dr:.1f} W from {short(in_net)}; "
                                          "current_a and bus_current_a must belong to the same operating point")
                    loss_by_block[b["name"]] = b_loss
                    useful += vin * dr - b_loss
                    continue

                out_net = g.resolve_net(str(b["out"]))
                i = amps[out_net] if makers.get(out_net) is b else 0.0
                if makers.get(out_net) is b and float(b.get("current_a") or 0.0) > i:  # load stated on the block itself
                    useful += volts[out_net] * (float(b["current_a"]) - i)
                    i = float(b["current_a"])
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
                elif bt == "buck_boost":
                    at = buck_boost_point(g, b, i, vin, volts[out_net], rds_map)
                    loss_by_block[b["name"]] = at["total"]
                    ic_loss_by_ref.update(at["parts"])
                    fresh[in_net] += (volts[out_net] * i + at["total"]) / vin
                else:
                    iq = float((g.nodes[b["ic"]].limits.get("iq_ma") if b.get("ic") in g.nodes else 0) or 0) / 1e3
                    b_loss = (vin - volts[out_net]) * i + vin * iq
                    loss_by_block[b["name"]] = b_loss
                    ref = b.get("ic") or b.get("part") or b.get("l")
                    if ref:
                        # copper between the pads heats the board, not the part
                        cu = i * i * copper_ohm(out_net, in_net) if bt in ("series", "filter", "switch") else 0.0
                        ic_loss_by_ref.update(g.split_heat(b, b_loss - cu) if b.get("part") else {ref: b_loss - cu})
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
                if cn.is_a("R") and cn.ends and (rv := ohms(cn.value)):
                    ends = cn.ends
                    touches_gnd = any(g.is_gnd_net(x) for x in ends)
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
        try:
            g.solution.update(solve_power_network(g))
        except (Uncheckable, KeyError):  # the rest of the board may not be entered yet; C4 asks for current_a then
            add("REVIEW", scope, "no-board-currents", "the other blocks do not solve yet, so this block is judged with its own current_a only")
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

    # What the board draws against what its source and its rails were promised to deliver
    for sname, sdata in g.supplies.items():
        snet = g.resolve_net(sname)
        draw = max(sol["amps_peak"].get(snet, 0.0), *(sol["corners"][c]["amps"].get(snet, 0.0) for c in (0, 1)))
        if sdata.get("i_max_a") is not None:
            _limit_check(add, "board", "supply-overload", f"{short(snet)} input current", draw, float(sdata["i_max_a"]), "A")
        else:
            add("INFO", "board", "supply-current", f"{short(snet)} draws up to {draw:.3g} A; give supplies.{sname}.i_max_a to judge it")
    for b in g.blocks:
        for port in b.get("ports") or []:
            if isinstance(port, dict) and port.get("dir") == "out" and port.get("i_max_a") is not None:
                try:
                    net = g.resolve_net(str(port["net"]))
                except Uncheckable as exc:
                    add("UNCHECKABLE", b["name"], "port-net", str(exc))
                    continue
                if net in sol["makers"] or net in sol["feeds"]:
                    load = max(sol["amps_peak"].get(net, 0.0), float(b.get("current_a") or 0.0), float(b.get("peak_a") or 0.0))
                    _limit_check(add, b["name"], "port-current", f"{short(net)} load on output port", load, float(port["i_max_a"]), "A")
    for net in sol["makers"]:
        rivals = [b["name"] for b in g.blocks if b.get("out") and not is_sink(b) and b["type"] not in NO_DRAW and g.resolve_net(str(b["out"])) == net]
        if len(rivals) > 1:
            add("REVIEW", "board", "shared-rail", f"{short(net)} is fed by {', '.join(rivals)}: all current was given to {rivals[0]}; check each of them at full load")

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
        d = 3 if f"{val:.3g}" != f"{lim:.3g}" else 6  # "100 A > 100 A" tells nobody anything
        add("VIOLATION", scope, rule, f"{label}: {val:.{d}g} {unit} > {lim:.{d}g} {unit} ({100 * ratio:.{0 if d == 3 else 2}f}%)")
    elif ratio > tight:
        add("REVIEW", scope, f"{rule}-tight", f"{label}: {val:.3g} {unit} of {lim:.3g} {unit} ({100 * ratio:.0f}%)")


def check_c4_stress(g: BoardGraph, target_block: str | None = None) -> CheckSummary:
    from board_graph import Finding, _summarize, note_if_nothing_checked, parse_range, parse_si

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

    def r_tol_of(b: dict[str, Any]) -> float:
        given = b.get("r_tol", g.spec.get("r_tol"))
        if given is None:
            g.assume("r-tol-1pct", "divider resistors are 1 % parts unless r_tol is given")
        return 0.01 if given is None else float(given)

    def check_feedback(b: dict[str, Any]) -> None:
        """Output window set by the feedback divider at the resistor and reference corners."""
        ic, name = b["ic"], b["name"]
        p, out_net = g.nodes[ic].limits, g.resolve_net(str(b["out"]))
        vmin, vmax = _block_v_range(g, out_net)
        fb = g.nodes[ic].pin_net(r"V?(FB|ADJ|SENSE)\d?")
        if not fb or fb == out_net:
            return
        rs = [t.ref for t in g.nets[fb].terminals if g.nodes[t.ref].is_a("R") and g.nodes[t.ref].ends]
        top = [ohms(g.nodes[r].value) for r in rs if set(behind_shunt(g, out_net)) & set(g.nodes[r].other_nets(fb))]
        low = [ohms(g.nodes[r].value) for r in rs if any(g.is_gnd_net(x) for x in g.nodes[r].other_nets(fb))]
        if p.get("vref") is None:
            add("MISSING", name, "missing-vref", f"{ic}: vref required (feedback pin is on divider)")
        elif not top or not low or not all(top) or not all(low) or len(top) + len(low) != len(rs):
            add("MISSING", name, "fb-not-read", f"{ic}: the network on {short(fb)} ({', '.join(rs) or 'no resistors'}) is not a plain divider from {short(out_net)} to GND; calculate V_out and record it")
        else:
            r1, r2, tol = 1.0 / sum(1.0 / r for r in top), 1.0 / sum(1.0 / r for r in low), r_tol_of(b)
            vr_lo, vr_hi = parse_range(p["vref"], f"{ic}.vref")
            v1 = vr_lo * (1.0 + r1 * (1.0 - tol) / (r2 * (1.0 + tol)))
            v2 = vr_hi * (1.0 + r1 * (1.0 + tol) / (r2 * (1.0 - tol)))
            if v1 < vmin or v2 > vmax:
                add("VIOLATION", name, "fb-divider", f"{'/'.join(rs)} sets [{v1:.2f}, {v2:.2f}] V outside [{vmin:g}, {vmax:g}] V")

    def check_enable(b: dict[str, Any], lo: float) -> None:
        """EN/UVLO divider threshold against the lowest input voltage."""
        ic = b["ic"]
        p, en = g.nodes[ic].limits, g.nodes[ic].pin_net(r"(EN|ENABLE|RUN|SHDN|UVLO)\d?(/.*)?")
        in_net = g.resolve_net(str(b["in"]))
        if not en:
            return
        up = [t.ref for t in g.nets[en].terminals if g.nodes[t.ref].is_a("R") and in_net in g.nodes[t.ref].other_nets(en)]
        dn = [t.ref for t in g.nets[en].terminals if g.nodes[t.ref].is_a("R") and any(g.is_gnd_net(x) for x in g.nodes[t.ref].other_nets(en))]
        if len(up) == 1 and len(dn) == 1 and (r1 := ohms(g.nodes[up[0]].value)) and (r2 := ohms(g.nodes[dn[0]].value)):
            if p.get("ven_rise_v") is None:
                add("MISSING", b["name"], "missing-ven", f"{ic}: ven_rise_v needed for EN divider {up[0]}/{dn[0]}")
            else:
                v_start = parse_range(p["ven_rise_v"])[1] * (1.0 + r1 * (1.0 + r_tol_of(b)) / (r2 * (1.0 - r_tol_of(b))))
                if v_start > lo:
                    add("VIOLATION", b["name"], "uvlo-too-high", f"{up[0]}/{dn[0]} starts {ic} at {v_start:.1f} V > V_in,min {lo:g} V")

    blocks_checked = 0
    for b in selected:
        bt, name = b["type"], b["name"]
        try:
            if bt in ("buck", "boost", "buck_boost", "linear", "series", "filter") and b.get("out") and out_i(b, True) <= 0:
                raise Uncheckable("no load current: give current_a or add the load blocks on its output")
            if bt in ("half_bridge", "three_phase_bridge") and (b.get("current_a") is None or b.get("fsw_khz") is None):
                raise Uncheckable("current_a and fsw_khz are required for a bridge")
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
                v_rip = min(vmax, max(vmin, hi / 2.0))  # ripple peaks at half the input
                ripple = v_rip * (1.0 - v_rip / hi) / (ind * (1.0 - l_tol) * fmin) if hi > v_rip else 0.0
                slow = float(p.get("ton_min_ns") or 0.0) * 1e-9
                if p.get("f_foldback") and slow > vmin / hi / fmax:  # the pulse cannot get shorter, so the coil sees it at full input
                    ripple = max(ripple, (hi - vmin) * slow / (ind * (1.0 - l_tol)))
                i_c, i_pk = out_i(b, False), out_i(b, True)
                pk_total = i_pk + ripple / 2.0
                _limit_check(add, name, "iout-max", f"{ic} output", i_c, float(p["iout_max"]), "A")
                _limit_check(add, name, "ilim-min", f"{coil_ref} peak vs {ic} I_lim,min", pk_total, float(p["ilim_min"]), "A")
                _limit_check(add, name, "inductor-sat", f"{coil_ref} peak vs I_sat", pk_total, float(q["isat_a"]), "A")
                _limit_check(add, name, "inductor-rms", f"{coil_ref} RMS", math.sqrt(i_c * i_c + ripple * ripple / 12.0), float(q["irms_a"]), "A")
                free = g.freewheel(b)
                if free and len(g.nodes[free].pins) == 2 and any(re.fullmatch(r"K|C|CATHODE", q.fn, re.I) and g.is_gnd_net(q.net) for q in g.nodes[free].pins.values()):
                    add("VIOLATION", name, "freewheel-reversed", f"{free} has its cathode on ground: it shorts the switch node each time the switch closes")
                if p.get("rds_ls_mohm") is None and free:
                    fl = g.nodes[free].limits
                    if fl.get("i_max_a") is None or fl.get("v_abs_max") is None:
                        add("MISSING", name, "missing-limits", f"{free} ({g.nodes[free].value}) carries the coil current while the switch is off: give i_max_a and v_abs_max (reverse voltage)")
                    else:
                        _limit_check(add, name, "freewheel-current", f"{free} average current", i_c * (1.0 - min(1.0, vmin / hi)), float(fl["i_max_a"]), "A")
                        _limit_check(add, name, "freewheel-voltage", f"{free} reverse voltage", hi, float(fl["v_abs_max"]), "V", tight=0.8)
                        hot_w = i_c * (1.0 - min(1.0, vmin / hi)) * float(fl.get("vf_v") or p.get("diode_vf_v") or 0.5)
                        if fl.get("p_max_w"):
                            _limit_check(add, name, "freewheel-heat", f"{free} loss", hot_w, float(fl["p_max_w"]), "W")
                        elif fl.get("rth_ja") and fl.get("tj_max"):
                            _limit_check(add, name, "freewheel-heat", f"{free} junction", ta_max + hot_w * float(fl["rth_ja"]), float(fl["tj_max"]), "C", tight=0.9)
                        elif hot_w > 0.25:
                            add("REVIEW", name, "freewheel-heat", f"{free} turns {hot_w:.2f} W into heat and nobody gave p_max_w, or rth_ja and tj_max")
                if p.get("ton_min_ns") and vmin / hi / fmax * 1e9 < float(p["ton_min_ns"]):
                    note = f"t_on {vmin / hi / fmax * 1e9:.0f} ns at {hi:g} V < t_on,min {p['ton_min_ns']:g} ns"
                    if p.get("f_foldback"):  # the datasheet says the chip slows down by itself and keeps regulating
                        add("REVIEW", name, "ton-min-foldback", f"{note}: the switching frequency falls to about {vmin / hi / float(p['ton_min_ns']) * 1e6:.0f} kHz; check ripple and noise there")
                    else:
                        add("VIOLATION", name, "ton-min", note)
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
                check_enable(b, lo)

            elif bt == "buck_boost":
                blocks_checked += 1
                buck_boost_stress(g, b, out_i(b, False), out_i(b, True), _limit_check, add, lambda net: [
                    float(g.nodes[t.ref].limits["i_rms_max_a"]) for n in behind_shunt(g, net) for t in g.nets[n].terminals if g.nodes[t.ref].is_a("C") and g.nodes[t.ref].limits.get("i_rms_max_a") is not None and any(g.is_gnd_net(x) for x in g.nodes[t.ref].ends)])
                check_enable(b, _block_v_range(g, str(b["in"]))[0])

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
                f_lo, f_hi = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")
                fmin = f_lo * 1e3 * (0.85 if f_lo == f_hi else 1.0)
                l_tol = float(q.get("tol", 0.2))
                i_c, i_pk = out_i(b, False), out_i(b, True)
                # Boost physics: inductor average current is WORST at V_in,min; ripple peaks at D=0.5 (if in [D_min, D_max])
                d_max = 1.0 - lo / vmax
                d_min = max(0.0, 1.0 - hi / vmin)
                d_rip = 0.5 if d_min <= 0.5 <= d_max else min((d_min, d_max), key=lambda x: abs(x - 0.5))
                ripple_max = vmax * d_rip * (1.0 - d_rip) / (ind * (1.0 - l_tol) * fmin)
                # Average coil current is the input current, losses included; check both ends and the ripple maximum between them
                def coil_avg(amps: float, vin: float) -> float:
                    ic_w, l_w, _ = _boost_loss_w(g, b, amps, vin, vmax)
                    return (vmax * amps + ic_w + l_w) / vin
                points = [lo, min(hi, 0.999 * vmax)] + ([vmax / 2.0] if lo < vmax / 2.0 < hi else [])
                pk_total = max(coil_avg(i_pk, v) + v * (1.0 - v / vmax) / (ind * (1.0 - l_tol) * fmin) / 2.0 for v in points)
                if p.get("vsw_max") is None:
                    add("MISSING", name, "missing-vsw", f"{ic}: vsw_max (switch-pin rating) is needed; the switch node swings to V_out {vmax:g} V")
                else:
                    _limit_check(add, name, "switch-voltage", f"{ic} switch node", vmax + float(b.get("overshoot_v") or 0.0), float(p["vsw_max"]), "V")
                _limit_check(add, name, "iout-max", f"{ic} output", i_c, float(p["iout_max"]), "A")
                _limit_check(add, name, "inductor-sat", f"{coil_ref} boost peak at V_in,min vs I_sat", pk_total, float(q["isat_a"]), "A")
                _limit_check(add, name, "ilim-min", f"{coil_ref} boost peak vs I_lim,min", pk_total, float(p["ilim_min"]), "A")
                _limit_check(add, name, "inductor-rms", f"{coil_ref} RMS at V_in,min", math.sqrt(coil_avg(i_c, lo) ** 2 + ripple_max ** 2 / 12.0), float(q["irms_a"]), "A")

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

            elif bt == "filter":
                blocks_checked += 1
                p = _node_limits(g, b["l"], "filter")
                _limit_check(add, name, "inductor-rms", f"{b['l']} RMS", out_i(b, False), float(p["irms_a"]), "A")
                _limit_check(add, name, "inductor-sat", f"{b['l']} peak vs I_sat", out_i(b, True), float(p["isat_a"]), "A")

            elif bt == "series":
                blocks_checked += 1
                ref = b["part"]
                p = _node_limits(g, ref, "series")
                i_c, i_pk = out_i(b, False) * g.share(b), out_i(b, True) * g.share(b)
                i_lim, why = float(p["i_max_a"]), (f" (hardest of {len(g.twins(b))} in parallel)" if len(g.twins(b)) > 1 else "")
                if re.search(r"PTC|polyfuse|resettable", f"{g.nodes[ref].value} {g.nodes[ref].footprint} {g.nodes[ref].about}", re.I) and ta_max > 23.0:
                    i_lim *= max(0.1, 1.0 - 0.008 * (ta_max - 23.0))
                    g.assume(f"{ref}:ptc-derating", f"{ref}: a PTC holds 0.8 % less per C above 23 C")
                    why = f" (holds {i_lim:.3g} A at {ta_max:g} C)"
                if (prog := set_limit(g, ref)) and prog[0] < i_lim:
                    i_lim, why = prog[0], f" (limit set by {prog[1]})"
                _limit_check(add, name, "series-current", f"{ref} current{why}", i_c, i_lim, "A")
                if i_c <= i_lim < i_pk:
                    i_top = g.nodes[ref].limits.get("i_peak_max_a")
                    slow = not (g.nodes[ref].is_a("U") or "set by" in why)  # fuses, diodes and beads ride through a pulse, an electronic limit does not
                    if slow and i_top is not None:
                        _limit_check(add, name, "series-peak", f"{ref} peak current", i_pk, float(i_top), "A")
                    else:
                        add("REVIEW" if slow else "VIOLATION", name, "series-peak", f"{ref} peak current{why}: {i_pk:.3g} A > {i_lim:.3g} A" + ("; compare the pulse with its time-current curve or give i_peak_max_a" if slow else ""))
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
                fets = (g.twins(b) if bt == "switch" else [b["high"], b["low"]] if bt == "half_bridge"
                        else list((b.get("high_fets") or []) + (b.get("low_fets") or [])))
                for ref in dict.fromkeys(fets):
                    p = _node_limits(g, ref, bt)
                    _limit_check(add, name, "vds-max", f"{ref} V_DS", v_top, float(p["vds_max"]), "V")
                    if not b.get("overshoot_v"):
                        add("REVIEW", name, "ringing-unbounded", f"{ref}: no overshoot_v specified (static V_in={hi:g} V only; add switching ringing or run C7 PCB loop L*di/dt)")
                    if p.get("vgs_max") and b.get("vgs_drive_v") is not None:
                        _limit_check(add, name, "vgs-overvoltage", f"{ref} V_GS drive", float(b["vgs_drive_v"]), float(p["vgs_max"]), "V")
                    if p.get("i_max_a") and out_i(b, True) > 0:
                        _limit_check(add, name, "fet-current", f"{ref} current", out_i(b, True) * (g.share(b) if bt == "switch" else 1.0), float(p["i_max_a"]), "A")
                # Gate-drive average supply current & driver power
                if bt in ("half_bridge", "three_phase_bridge") and b.get("fsw_khz"):
                    f_hz = float(b["fsw_khz"]) * 1e3
                    i_gate = sum(float(g.nodes[r].limits["qg_nc"]) * 1e-9 * f_hz for r in fets if r in g.nodes and g.nodes[r].limits.get("qg_nc"))
                    if b.get("gate_supply_max_ma") is not None:
                        _limit_check(add, name, "gate-drive-current", f"{name} gate drive", i_gate * 1e3, float(b["gate_supply_max_ma"]), "mA")
                    else:
                        add("INFO", name, "gate-drive-current", f"{name} gate drive requires {i_gate * 1e3:.1f} mA average")

            elif bt == "led":
                blocks_checked += 1
                amps = led_amps(g, b, _block_v_range(g, str(b["in"]))[1])
                duty = float(b.get("duty", 1.0))
                for ref in sorted(g.block_members(b)):
                    if ref != b["r"]:
                        p = g.nodes[ref].limits
                        _limit_check(add, name, "led-current", f"{ref} average current through {b['r']}", amps * duty, float(p["i_max_a"]), "A")
                        if duty < 1.0 and p.get("i_peak_max_a") is None and amps > float(p["i_max_a"]):
                            add("MISSING", name, "led-peak", f"{ref} is pulsed with {amps:.3g} A, above its continuous {float(p['i_max_a']):g} A; give limits.i_peak_max_a")
                        elif duty < 1.0 and p.get("i_peak_max_a") is not None:
                            _limit_check(add, name, "led-peak", f"{ref} pulse current through {b['r']}", amps, float(p["i_peak_max_a"]), "A")
                size = re.search(r"(?<!\d)(01005|0201|0402|0603|0805|1206|1210|2010|2512)(?!\d|Metric)", g.nodes[b["r"]].footprint)
                rating = g.nodes[b["r"]].limits.get("p_max_w") or (CHIP_RESISTOR[size[1]][0] if size else None)
                heat = amps * amps * ohms(g.nodes[b["r"]].value) * float(b.get("duty", 1.0))
                if rating:
                    warm = max(0.0, min(1.0, 1.0 - (ta_max - 70.0) / 85.0))  # chip resistors: full power to 70 C, none at 155 C
                    _limit_check(add, name, "resistor-heat", f"{b['r']} in the LED string", heat, max(float(rating) * warm, 1e-6), "W", tight=0.5)
                else:
                    add("MISSING", name, "resistor-unrated", f"{b['r']} turns {heat:.2g} W into heat; give limits.p_max_w")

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
                    weak = [((g.nodes[r].limits.get("v_abs_max") or g.nodes[r].limits.get("vds_max")) if r in g.nodes else None, r) for r in prot_list]
                    if any(v is None for v, _ in weak):
                        add("MISSING", name, "clamp-vabs", f"{ref}: v_abs_max (or vds_max) missing for {', '.join(r for v, r in weak if v is None)}")
                    else:
                        v_min_prot, ref_min = min((float(v), r) for v, r in weak)
                        others = [f"{r} {float(v):g} V" for v, r in sorted(weak, key=lambda x: (float(x[0]), x[1])) if float(v) < float(p["vc_max"]) and r != ref_min]
                        if float(p["vc_max"]) > v_min_prot:
                            add("VIOLATION", name, "tvs-clamp-too-high",
                                f"{ref} clamps at V_C={p['vc_max']:g} V > {ref_min} {'v_abs_max' if g.nodes[ref_min].limits.get('v_abs_max') else 'vds_max'} {v_min_prot:g} V" + (f", also {', '.join(others[:6])}" if others else ""))
            if bt in ("buck", "boost", "buck_boost", "linear"):
                check_feedback(b)
        except Uncheckable as exc:
            add("UNCHECKABLE", name, "stress-input", str(exc))

    # MNA-backed resistor & capacitor stress across the board (or selected block)
    allowed_refs = None if target_block is None else set().union(*(g.block_members(b) for b in selected))
    # Build worst-case solved voltages per net across corners (or declared net ranges if standalone)
    v_lo_map: dict[str, float] = {}
    v_hi_map: dict[str, float] = {}
    only_declared: set[str] = set()  # a range from the file, no solved voltage
    if sol.get("corners"):
        for nname in g.nets:
            los = [sol["corners"][c].get("mna_volts_lo", sol["corners"][c]["mna_volts"])[nname] for c in (0, 1) if nname in sol["corners"][c]["mna_volts"]]
            his = [sol["corners"][c].get("mna_volts_hi", sol["corners"][c]["mna_volts"])[nname] for c in (0, 1) if nname in sol["corners"][c]["mna_volts"]]
            if los and his:
                v_lo_map[nname], v_hi_map[nname] = min(los), max(his)
            elif g.nets[nname].v_range is not None:
                v_lo_map[nname], v_hi_map[nname] = g.nets[nname].v_range
                only_declared.add(nname)
    else:
        for nname, nn in g.nets.items():
            if nn.is_gnd:
                v_lo_map[nname] = v_hi_map[nname] = 0.0
            elif nn.v_range is not None:
                v_lo_map[nname], v_hi_map[nname] = nn.v_range
        for nname, v in (sol.get("standalone_mna") or ({},))[0].items():  # divider nodes inside a block audited alone
            v_lo_map.setdefault(nname, min(0.0, v))
            v_hi_map.setdefault(nname, max(0.0, v))

    res_checked = cap_checked = res_seen = cap_seen = 0
    pack_heat: dict[str, list[tuple[float, float]]] = defaultdict(list)  # pack -> (watts, rating) of each element
    unrated: list[str] = []
    loose_caps: list[str] = []
    shunts: list[str] = []
    unrated_shunts: list[str] = []
    bare_res: list[str] = []
    in_series = {r for b in g.blocks if b.get("type") == "series" for r in g.twins(b)}
    is_gate = lambda t: g.nodes[t.ref].is_a("Q") and bool(re.fullmatch(r"G\d?|GATE\d?", t.fn, re.I))

    def gate_path(net: str, ref: str) -> float | None:
        """Ohms of everything that pulls at a gate net beside this resistor (inf: nothing does), or None when the net is no gate net.

        A gate takes no steady current, so the two voltage ranges at the ends of its resistor say nothing; a pull resistor behind it does."""
        pulls = 0.0
        if not any(is_gate(t) for t in g.nets[net].terminals):
            return None
        for t in g.nets[net].terminals:
            cn = g.nodes[t.ref]
            if t.ref == ref or cn.is_a("(C|D|TP)") or is_gate(t):
                continue
            if not cn.is_a("R") or not (v := ohms(cn.value)):
                return None
            if not any(only_diodes(x, t.ref) for x in cn.other_nets(net)):
                pulls += 1.0 / v
        return 1.0 / pulls if pulls else math.inf

    def only_diodes(net: str, ref: str) -> bool:
        rest = [g.nodes[t.ref] for t in g.nets[net].terminals if t.ref != ref]
        return any(cn.is_a("D") for cn in rest) and all(cn.is_a("(D|TP)") for cn in rest)

    def turn_off_path(ref: str, ends: list[str]) -> bool:
        """A resistor in series with a diode, side by side with the gate resistor: it carries the turn-off pulse and nothing else."""
        if len(ends) != 2:
            return False
        linked = lambda a, b: any(g.nodes[t.ref].is_a("R") and t.ref != ref and b in g.nodes[t.ref].other_nets(a) for t in g.nets[a].terminals)
        for mid, other in (ends, ends[::-1]):
            if only_diodes(mid, ref):
                far = {x for t in g.nets[mid].terminals if g.nodes[t.ref].is_a("D") for x in g.nodes[t.ref].other_nets(mid)}
                if any(linked(other, x) and any(is_gate(t) for n in (other, x) for t in g.nets[n].terminals) for x in far):
                    return True
        return False

    for ref, cn in sorted(g.nodes.items()):
        if allowed_refs is not None and ref not in allowed_refs:
            continue
        if cn.is_a("R") and not cn.ends and len(cn.pins) >= 4 and ref not in in_series:  # a shunt with two pins for the current and two for the voltage
            rv, amps, rating = ohms(cn.value), cn.limits.get("i_rms_a"), cn.limits.get("p_max_w")
            if amps is not None and rating and rv:
                res_seen += 1
                res_checked += 1
                _limit_check(add, target_block or "board", "resistor-heat", f"{ref} ({cn.value}) at its stated current", float(amps) ** 2 * rv, float(rating), "W", tight=0.5)
            elif amps is not None:
                res_seen += 1
                unrated_shunts.append(ref)
            elif rv and rv < 1.0:
                res_seen += 1
                shunts.append(ref)
        if cn.is_a("R") and cn.ends:
            res_seen += 1
            rv = ohms(cn.value)
            size_m = re.search(CHIP_SIZE, cn.footprint)
            ends = cn.ends
            if not rv:
                continue
            behind = next((v for e in ends if (v := gate_path(e, ref)) is not None), None)
            if behind == math.inf or turn_off_path(ref, ends):
                res_checked += 1
                continue  # in series with a gate: only charging pulses flow, two voltage ranges say nothing about them
            if cn.limits.get("i_rms_a") is not None and (size_m or cn.limits.get("p_max_w")):
                rating = float(cn.limits.get("p_max_w") or CHIP_RESISTOR[size_m[1]][0])
                if rv < 1.0 and not cn.limits.get("p_max_w") and float(cn.limits["i_rms_a"]) ** 2 * rv > rating:
                    unrated_shunts.append(ref)
                    continue
                res_checked += 1
                _limit_check(add, target_block or "board", "resistor-heat", f"{ref} ({cn.value}) at its stated current", float(cn.limits["i_rms_a"]) ** 2 * rv, rating, "W", tight=0.5)
                continue
            if rv < 1.0:  # two declared rail ranges say nothing about the current through a shunt; its block does
                fixed = sol["corners"][1]["volts"] if sol.get("corners") else g.nets
                if ref in in_series or ends[0] == ends[1] or rv <= 0:
                    continue
                known = [x for x in ends if x in fixed or g.is_gnd_net(x)]
                if known and all(x in known or x not in v_hi_map or x in only_declared for x in ends):
                    shunts.append(ref)
                if known or any(x not in v_hi_map or x in only_declared for x in ends):  # both ends unknown: a gate or snubber resistor
                    continue
            if ends[0] == ends[1] or ends[0] not in v_hi_map or ends[1] not in v_hi_map:
                continue
            if not size_m and not cn.limits.get("p_max_w"):
                share = 1.0 if behind is None else rv / (rv + behind)
                if max(abs(v_hi_map[ends[0]] - v_lo_map[ends[1]]), abs(v_hi_map[ends[1]] - v_lo_map[ends[0]])) ** 2 * share ** 2 / rv > 0.05:
                    bare_res.append(f"{ref} ({cn.value})")
                continue
            res_checked += 1
            # Use exact MNA voltage drop when solved in corners, else worst-case envelope difference
            if sol.get("corners") and all(ref in sol["corners"][c]["mna_resistors"] for c in (0, 1)):
                dv = max(sol["corners"][c]["mna_resistors"][ref][0] for c in (0, 1))
            elif not sol.get("corners") and ref in (sol.get("standalone_mna") or ({}, {}))[1]:
                dv = sol["standalone_mna"][1][ref][0]
            else:
                dv = max(abs(v_hi_map[ends[0]] - v_lo_map[ends[1]]), abs(v_hi_map[ends[1]] - v_lo_map[ends[0]]))
                if not any(g.is_gnd_net(x) for x in ends) and (ridden := g.ride_dv(*ends)) is not None:
                    dv = ridden  # gate and source of an upper transistor move together
                if behind is not None:
                    dv *= rv / (rv + behind)
            size = size_m[1] if size_m else "no chip size"
            p_max, v_max = CHIP_RESISTOR[size] if size_m else (0.0, math.inf)
            if "@" in ref:  # one element of a pack: a 4 x 0603 pack is rated 62.5 mW each, its neighbours heat it
                p_max *= 0.625
            if cn.limits.get("p_max_w"):
                p_max = float(cn.limits["p_max_w"])
            if ta_max > 70.0:
                p_max *= max(0.01, (155.0 - ta_max) / 85.0)
            watts = dv * dv / rv
            if "@" in ref:
                pack_heat[ref.split("@")[1]].append((watts, p_max))
            if dv > v_max or watts > p_max:
                add("VIOLATION", target_block or "board", "resistor-stress",
                    f"{ref} {cn.value} ({size}): {dv:.3g} V, {1e3 * watts:.3g} mW exceeds limit ({v_max:g} V, {1e3 * p_max:.0f} mW)")
            elif watts > 0.5 * p_max:
                add("REVIEW", target_block or "board", "resistor-tight",
                    f"{ref} {cn.value} ({size}): {1e3 * watts:.3g} mW > 50% of {1e3 * p_max:.0f} mW")

        elif cn.is_a("C") and cn.ends:
            ends = cn.ends
            cap_seen += 1
            if ends[0] == ends[1] or ends[0] not in v_hi_map or ends[1] not in v_hi_map:
                if ends[0] != ends[1] and cn.rated_v() is not None:
                    fns = {t.fn.upper() for n in ends for t in g.nets[n].terminals if g.nodes[t.ref].is_a("U")}
                    if any(re.fullmatch(r"V?B(OO)?ST\d?|BOOT\d?|CB(OOT)?|BS", f) for f in fns) and any(re.fullmatch(r"SW\d?|LX\d?|PH(ASE)?\d?|VSW", f) for f in fns):
                        continue  # a bootstrap capacitor where it belongs
                    loose_caps.append(f"{ref} ({cn.value}) on {'/'.join(short(x) for x in ends if x not in v_hi_map)}")
                continue
            v_rat = cn.rated_v()
            if v_rat is None:
                unrated.append(f"{ref} ({cn.value or '?'}, {max(abs(v_hi_map[e]) for e in ends):g} V)")
                continue
            cap_checked += 1
            stress = max(abs(v_hi_map[ends[0]] - v_lo_map[ends[1]]), abs(v_hi_map[ends[1]] - v_lo_map[ends[0]]))
            if not any(g.is_gnd_net(x) for x in ends):  # rails that move together differ little at any one moment
                apart = same_moment_dv(g, *ends)
                stress = stress if apart is None else apart
            elif any(g.is_gnd_net(x) for x in ends):  # a regulated rail may sit at the top of its range
                stress = max([stress] + [max(abs(x) for x in g.nets[n].v_range) for n in ends if g.nets[n].v_range and not g.is_gnd_net(n)])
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

    if loose_caps:
        add("REVIEW", target_block or "board", "cap-net-unknown", f"{len(loose_caps)} rated capacitor(s) sit on nets without a known voltage (charge pumps, bootstraps, signals): {', '.join(loose_caps[:6])}; give nets.<name>.v_range where it can matter")
    if shunts:
        add("MISSING", target_block or "board", "shunt-not-judged", f"{', '.join(shunts[:8])}: below 1 ohm, heat follows from the current; give each limits.i_rms_a, or a 'series' block with p_max_w")
    if unrated_shunts:
        add("MISSING", target_block or "board", "shunt-not-judged", f"{', '.join(unrated_shunts[:8])}: the current is given, but not limits.p_max_w, or the value cannot be read. Metal shunts often carry two to three times what a chip resistor of their size does, so the size does not tell")
    if bare_res:
        add("MISSING", target_block or "board", "resistor-unrated", f"{', '.join(bare_res[:8])}: more than 50 mW is possible and neither the footprint nor p_max_w tells the rating")
    if unrated:
        add("REVIEW", target_block or "board", "cap-unrated", f"{len(unrated)} capacitor(s) on known rails have no voltage rating in the value or limits.v_abs_max: {', '.join(unrated[:8])}")
    for pack, rows in sorted(pack_heat.items()):
        total, one = sum(w for w, _ in rows), rows[0][1]
        if len(rows) > 1 and total > 2.0 * one:
            add("REVIEW", target_block or "board", "pack-heat", f"{pack}: {len(rows)} elements make {1e3 * total:.0f} mW together in one body, each is rated about {1e3 * one:.0f} mW; look up the limit of the whole pack")
    if not blocks_checked and not res_checked and not cap_checked:
        note_if_nothing_checked(g, add, "c4", "no power block, resistor, or capacitor could be judged")
    return _summarize("c4_stress", "C4 Absolute-Max Stress, Derating & Protection", findings,
                      f"{blocks_checked} power/protection blocks, {res_checked} of {res_seen} resistors, {cap_checked} of {cap_seen} capacitors")

