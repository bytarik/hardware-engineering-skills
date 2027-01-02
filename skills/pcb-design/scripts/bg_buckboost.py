#!/usr/bin/env python3
"""Four-switch buck-boost converters: which transistor sits where, the working point, and the limits it is compared with.

Imported by the board graph checks; stdlib only.
Above V_out the input leg switches (buck), below it the output leg (boost). Within 10 % of V_out most controllers run both; that region is only ever a question.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from netlist_rules import Uncheckable, ohms, short

if TYPE_CHECKING:
    from board_graph import BoardGraph

SWITCH_PIN = re.compile(r"(V?SW|LX|L|PH|PHASE)_?[12AB]", re.I)
NEAR = 0.1  # both legs switch while V_in is this close to V_out
BOTH_LEGS = 0.85  # on-time the input leg keeps there; controllers hold 10 to 20 % for the other one
COIL_TYPES = ("buck", "boost", "buck_boost")
PLACES = ("in_hi", "in_lo", "out_hi", "out_lo")


def behind_shunt(g: BoardGraph, net: str) -> list[str]:
    """The net itself and every net but ground that a resistor below 0.1 ohm joins to it."""
    return list(dict.fromkeys([net] + [n for r in shunts(g, net) for n in g.nodes[r].other_nets(net) if not g.is_gnd_net(n)]))


def shunts(g: BoardGraph, net: str) -> list[str]:
    """Two-ended resistors below 0.1 ohm on a net."""
    return list(dict.fromkeys(t.ref for t in g.nets[net].terminals if g.nodes[t.ref].is_a("R") and g.nodes[t.ref].ends and (v := ohms(g.nodes[t.ref].value)) is not None and v < 0.1))


def thermal_ohm(lim: dict[str, Any]) -> float | None:
    """Junction to air: from the datasheet figure, or through a heat sink."""
    if lim.get("rth_jc") is not None and lim.get("rth_sa") is not None:
        return float(lim["rth_jc"]) + float(lim.get("rth_cs") or 0.0) + float(lim["rth_sa"])
    return float(lim["rth_ja"]) if lim.get("rth_ja") is not None else None


def _to_ground(g: BoardGraph, net: str) -> bool:
    return g.is_gnd_net(net) or any(g.is_gnd_net(n) for r in shunts(g, net) for n in g.nodes[r].other_nets(net))


def buck_boost_legs(g: BoardGraph, b: dict[str, Any]) -> dict[str, Any] | None:
    """Coil, switch nodes, and the transistors of the four places, all read from the wiring; None when no coil lies between two switch pins."""
    ic = g.nodes.get(str(b.get("ic")))
    sw = list(dict.fromkeys(p.net for p in sorted(ic.pins.values(), key=lambda p: p.fn) if SWITCH_PIN.fullmatch(p.fn) and not g.is_gnd_net(p.net))) if ic else []
    coil = next(((t.ref, a, z) for a in sw for t in g.nets[a].terminals if g.nodes[t.ref].is_a("L")
                 for far in g.nodes[t.ref].other_nets(a) if not g.is_gnd_net(far) for z in behind_shunt(g, far) if z in sw and z != a), None)
    if not coil:
        return None
    coil = (coil[0], *sorted(coil[1:], key=sw.index))
    rails = {}
    for side in ("in", "out"):
        try:
            rails[side] = g.resolve_net(str(b.get(side)))
        except Uncheckable:
            rails[side] = None
    found: dict[str, dict[str, list[str]]] = {}
    for node in coil[1:]:
        at = found[node] = {"in": [], "out": [], "low": [], "odd": []}
        for ref in dict.fromkeys(t.ref for t in g.nets[node].terminals if g.nodes[t.ref].is_a("Q") and not re.fullmatch(r"G\d?|GATE\d?", t.fn, re.I)):
            ends = {p.net for p in g.nodes[ref].pins.values() if not re.fullmatch(r"G\d?|GATE\d?", p.fn, re.I)} - {node, *coil[1:]}
            places = [s for s in ("in", "out") if rails[s] in ends] + ["low"] * any(_to_ground(g, n) for n in ends)
            for place in places or ["odd"]:
                at[place].append(ref)
    first, last = coil[1:] if not found[coil[1]]["out"] and not found[coil[2]]["in"] else coil[:0:-1]
    return {"coil": coil[0], "crossed": first != coil[1], "sw_in": first, "sw_out": last, "in_hi": found[first]["in"], "in_lo": found[first]["low"], "out_hi": found[last]["out"], "out_lo": found[last]["low"],
            "odd": found[first]["odd"] + found[last]["odd"] + found[first]["out"] + found[last]["in"]}


def guess_rails(g: BoardGraph, ic: str) -> tuple[str, str] | None:
    """(input, output) of a four-switch converter nobody described yet: the far ends of its upper transistors, or the supply pins of the chip."""
    leg = buck_boost_legs(g, {"ic": ic, "type": "buck_boost"})
    if leg is None:
        return None
    rails = []
    for node, pin in zip(sorted((leg["sw_in"], leg["sw_out"]), key=lambda n: min(p.fn for p in g.nodes[ic].pins.values() if p.net == n)), (r"P?V?IN\d?|PVIN|VI", r"V?OUT\d?|VO")):
        ends = [n for t in g.nets[node].terminals if g.nodes[t.ref].is_a("Q") for n in {p.net for p in g.nodes[t.ref].pins.values() if re.fullmatch(r"D\d?|DRAIN", p.fn, re.I)} if n != node and not _to_ground(g, n)]
        rails.append(ends[0] if ends else g.nodes[ic].pin_net(pin))
    return (rails[0], rails[1]) if all(rails) and rails[0] != rails[1] else None


def transistors(leg: dict[str, Any] | None) -> list[str]:
    return list(dict.fromkeys(r for k in PLACES for r in leg[k])) if leg else []


def wiring_faults(g: BoardGraph, b: dict[str, Any], leg: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    """(level, rule, text) for a power stage that is not the one this calculation is made for."""
    if leg is None:
        return [("VIOLATION", "missing-inductor", f"no inductor between two switch pins of {b['ic']}")]
    if not transistors(leg) and not leg["odd"]:
        return []  # all four are inside the chip
    out = [("REVIEW", "legs-swapped", f"the leg at {g.sheet_short(leg['sw_in'])} feeds the coil from {b['in']}, and its pin has the higher number at {b['ic']}; most controllers want their first switch pin on the input side, so compare with the datasheet")] if leg["crossed"] else []
    for place, text in (("in_hi", f"from {b['in']} to {g.sheet_short(leg['sw_in'])}"), ("in_lo", f"from {g.sheet_short(leg['sw_in'])} to ground"),
                        ("out_hi", f"from {g.sheet_short(leg['sw_out'])} to {b['out']}"), ("out_lo", f"from {g.sheet_short(leg['sw_out'])} to ground")):
        if leg[place]:
            continue
        node = leg["sw_in" if place.startswith("in") else "sw_out"]
        far = lambda n: g.is_gnd_net(n) if place.endswith("lo") else n == g.resolve_net(str(b["in" if place == "in_hi" else "out"]))
        diode = next((t.ref for t in g.nets[node].terminals if g.nodes[t.ref].is_a("D") and any(far(n) for n in g.nodes[t.ref].other_nets(node))), None)
        out.append(("UNCHECKABLE", "two-switch", f"{diode} takes the place of the transistor {text}: only converters with four switches are calculated, this one runs its two together at a higher coil current") if diode
                   else ("VIOLATION", "bridge-incomplete", f"no transistor {text}" + (f"; {', '.join(leg['odd'])} go(es) elsewhere" if leg["odd"] else "")))
    return out


def chip_role(leg: dict[str, Any] | None) -> str:
    return "buck_boost_chip" if leg and not transistors(leg) and not leg["odd"] else "buck_boost"


def _stage(g: BoardGraph, b: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], float]:
    """(legs, limits of the chip, limits of the coil, henry), or Uncheckable."""
    from bg_checks import _node_limits
    from board_graph import parse_si
    leg = buck_boost_legs(g, b)
    if faults := [f for f in wiring_faults(g, b, leg) if f[0] != "REVIEW"]:
        raise Uncheckable(faults[0][2])
    chip, coil = _node_limits(g, b["ic"], chip_role(leg)), _node_limits(g, leg["coil"], "inductor")
    if not (henry := parse_si(g.nodes[leg["coil"]].value, "H")):
        raise Uncheckable(f"{leg['coil']}: cannot parse inductance from '{g.nodes[leg['coil']].value}'")
    return leg, chip, coil, henry


def share(g: BoardGraph, b: dict[str, Any], n: int) -> float:
    """Part of the current in the hardest-working of n transistors side by side."""
    if n < 2:
        return 1.0
    if b.get("unbalance") is None:
        g.assume("parallel-unbalance", "the hardest-working of parallel parts carries 1.2 times its even share (unbalance)")
    return min(1.0, float(b.get("unbalance") or 1.2) / n)


def duties(vin: float, vout: float, both: bool = False) -> dict[str, float]:
    """On-time of each place. `both`: V_in is near V_out and the input leg keeps a minimum off-time that the output leg makes up for."""
    top = BOTH_LEGS if both else min(1.0, vout / vin)
    low = max(0.0, 1.0 - top * vin / vout)
    return {"in_hi": top, "in_lo": 1.0 - top, "out_hi": 1.0 - low, "out_lo": low}


def ripple(vin: float, vout: float, henry: float, f_hz: float, both: bool = False) -> float:
    """Peak-to-peak coil current."""
    on = duties(vin, vout, both)
    return (vout * on["in_lo"] if vin > vout else vin * on["out_lo"]) / (henry * f_hz)


def buck_boost_point(g: BoardGraph, b: dict[str, Any], i_out: float, vin: float, vout: float, scale: dict[str, float] | None = None, both: bool = False) -> dict[str, Any]:
    """Working point: average coil current, heat of every part (the hardest-working one of a parallel group), and the sum of all losses."""
    from bg_checks import _node_limits, gate_times_ns
    from board_graph import parse_range
    if vin <= 0 or vout <= 0:
        raise Uncheckable(f"'{b['name']}': no working point at {vin:g} V in and {vout:g} V out")
    leg, p, q, henry = _stage(g, b)
    scale = scale or {}
    f_hz = parse_range(p["fsw_khz"], f"{b['ic']}.fsw_khz")[1] * 1e3
    duty, d_i = duties(vin, vout, both), ripple(vin, vout, henry, f_hz, both)
    runs = {"in": both or vin > vout, "out": both or vin < vout}
    dcr = float(q["dcr_mohm"]) / 1e3
    iq = float(p.get("iq_ma") or 1.0) / 1e3
    i_l = i_out / duty["out_hi"]
    discrete = transistors(leg)
    if not discrete and p.get("efficiency"):
        eff = float(p["efficiency"])
        g.assume(f"{b['ic']}:efficiency", f"{b['ic']}: efficiency {eff:g} holds at this input voltage and load")
        i_l /= eff if runs["out"] else 1.0
        total, coil_w = vout * i_out * (1.0 / eff - 1.0), (i_l * i_l + d_i * d_i / 12.0) * dcr
        return {"i_l": i_l, "parts": {b["ic"]: max(0.0, total - coil_w)}, "coil_w": coil_w, "total": max(total, coil_w)}
    dead_ns = b.get("t_dead_ns", p.get("t_dead_ns"))
    if dead_ns is None:
        g.assume(f"{b['name']}:dead-50ns", f"'{b['name']}': 50 ns dead time per edge (t_dead_ns)")
        dead_ns = 50.0

    def die(ref: str, place: str, n: int, lim: dict[str, Any], ohm: float, amps: float) -> float:
        """Heat of one transistor that carries `amps` of the coil current."""
        side, upper = place.split("_")
        mates = [g.nodes[r].limits for r in leg[f"{side}_{'lo' if upper == 'hi' else 'hi'}"]]
        volts, swing = (vin if side == "in" else vout), d_i / 2.0 * amps / max(i_l, 1e-9)
        watts = (amps * amps + swing * swing / 3.0) * ohm * duty[place]
        if runs[side] and place in ("in_hi", "out_lo"):  # commutates hard and clears the diode of its partner; that one switches at zero volts
            on, off = gate_times_ns(g, b, ref) if discrete else [float(p.get("t_sw_ns") or 20.0)] * 2
            watts += 0.5 * volts * (max(0.0, amps - swing) * on + (amps + swing) * off) * 1e-9 * f_hz
            watts += sum(float(x.get("qrr_nc") or 0.0) for x in mates) * 1e-9 * volts * f_hz / n
            watts += 0.5 * (n * float(lim.get("coss_pf") or 0.0) + sum(float(x.get("coss_pf") or 0.0) for x in mates)) * 1e-12 * volts * volts * f_hz / n
        elif runs[side]:
            watts += 2.0 * float(lim.get("vsd_v") or 0.9) * amps * float(dead_ns) * 1e-9 * f_hz
        return watts

    for _ in range(40):
        parts: dict[str, float] = defaultdict(float)
        total = 0.0
        for place in PLACES:
            refs = leg[place] if discrete else [b["ic"]]
            for r in refs:
                if discrete:
                    lim = _node_limits(g, r, "half_bridge")
                    ohm = float(lim["rds_hot_mohm"]) / 1e3 * scale.get(r, 1.0)
                else:
                    lim = p
                    ohm = float(p["rds_hs_mohm" if place.endswith("hi") else "rds_ls_mohm"]) / 1e3 * scale.get(r, 1.0 if p.get("rds_is_hot") else 1.6)
                parts[r] += die(r, place, len(refs), lim, ohm, i_l * share(g, b, len(refs)))
                total += die(r, place, len(refs), lim, ohm, i_l / len(refs))
        if discrete:
            charge = sum(float(g.nodes[r].limits["qg_nc"]) for side in ("in", "out") if runs[side] for r in leg[f"{side}_hi"] + leg[f"{side}_lo"])
            feed = float(b.get("gate_supply_v") or vin)
            if b.get("gate_supply_v") is None:
                g.assume(f"{b['name']}:gate-supply", f"'{b['name']}': {b['ic']} makes its gate drive from the input voltage (gate_supply_v, when an external supply feeds it)")
            own = vin * iq + feed * charge * 1e-9 * f_hz
        else:
            g.assume("buck-boost-loss-margin", "estimated loss of a buck-boost chip carries a 25% margin; supply datasheet 'efficiency' to override")
            own = 0.25 * total + 1.25 * vin * iq
        parts[b["ic"]] += own
        coil_w = (i_l * i_l + d_i * d_i / 12.0) * dcr
        total += own + coil_w
        before, i_l = i_l, max(i_out / duty["out_hi"], (vout * i_out + total) / (vin * duty["in_hi"]) if runs["out"] else 0.0)
        if abs(i_l - before) < 1e-6 * max(1.0, i_l):
            break
        if i_l > 20.0 * max(i_out, 1e-3) * max(1.0, vout / vin):
            raise Uncheckable(f"'{b['name']}': the losses run away at {vin:g} V input, so this load cannot be reached")
    return {"i_l": i_l, "parts": dict(parts), "coil_w": coil_w, "total": total}


def _sweep(lo: float, hi: float, vout: float) -> list[float]:
    """Input voltages that include the worst point of every formula here."""
    return sorted({lo, hi, *(lo + (hi - lo) * k / 16.0 for k in range(1, 16)), *(v for v in (vout / 2.0, 2.0 * vout) if lo < v < hi)})


def buck_boost_stress(g: BoardGraph, b: dict[str, Any], i_c: float, i_pk: float, limit, add, rated_caps) -> None:
    """C4: input range, coil, current limit, transistor voltage and current, capacitor ripple current."""
    from bg_checks import _block_v_range, _node_limits
    from board_graph import parse_range
    name, ic = b["name"], b["ic"]
    leg, p, q, henry = _stage(g, b)
    (lo, hi), (vmin, vmax) = _block_v_range(g, str(b["in"])), _block_v_range(g, str(b["out"]))
    if lo < float(p["vin_min"]) or hi > float(p["vin_max"]):
        add("VIOLATION", name, "vin-range", f"{ic} input [{lo:g}, {hi:g}] V outside [{p['vin_min']:g}, {p['vin_max']:g}] V")
    f_lo, f_hi = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")
    f_min, l_min = f_lo * 1e3 * (0.85 if f_lo == f_hi else 1.0), henry * (1.0 - float(q.get("tol", 0.2)))

    def worst(v: float, w: float, both: bool = False) -> tuple[float, float, float]:
        """(peak, RMS, input voltage) of the coil current at V_in = v and V_out = w."""
        d_i = ripple(v, w, l_min, f_min, both)
        return buck_boost_point(g, b, i_pk, v, w, None, both)["i_l"] + d_i / 2.0, math.hypot(buck_boost_point(g, b, i_c, v, w, None, both)["i_l"], d_i / math.sqrt(12.0)), v

    spots = [(v, w) for w in dict.fromkeys((vmin, vmax)) for v in _sweep(lo, hi, w)]
    seen = [worst(v, w) for v, w in spots]
    (i_top, _, v_top), i_rms = max(seen), max(x[1] for x in seen)
    coil, i_sat, i_lim, i_heat = leg["coil"], float(q["isat_a"]), float(p["ilim_min"]), float(q["irms_a"])
    limit(add, name, "inductor-sat", f"{coil} peak at {v_top:.3g} V input vs I_sat", i_top, i_sat, "A")
    limit(add, name, "ilim-min", f"{coil} peak vs {ic} I_lim,min", i_top, i_lim, "A")
    limit(add, name, "inductor-rms", f"{coil} RMS", i_rms, i_heat, "A")
    near = [(min(max(w * k, lo), hi), w) for w in dict.fromkeys((vmin, vmax)) for k in (1.0 - NEAR, 1.0, 1.0 + NEAR) if lo <= w * (1.0 + NEAR) and hi >= w * (1.0 - NEAR)]
    if near:  # how the chip handles this region is its maker's secret, so a limit that only breaks here is a question
        both = [worst(v, w, True) for v, w in near]
        for have, sure, top, what in ((max(both)[0], i_top, min(i_sat, i_lim), "peak"), (max(x[1] for x in both), i_rms, i_heat, "RMS")):
            if have > top >= sure:
                add("REVIEW", name, "both-legs-current", f"{coil} {what} may reach {have:.3g} A of {top:.3g} A while V_in is within 10 % of V_out and both legs switch; read how {ic} handles that region")
        ta = g.ambient_c[1] if g.ambient_c else 25.0
        two, one = ([buck_boost_point(g, b, i_c, v, w, None, mode)["parts"] for v, w in rows] for rows, mode in ((near, True), ([(v, w) for v in (lo, hi) for w in (vmin, vmax)], False)))
        for ref in [ic, *transistors(leg)]:
            m = g.nodes[ref].limits
            hot, sure = (max(x.get(ref, 0.0) for x in rows) for rows in (two, one))
            if (rth := thermal_ohm(m)) and m.get("tj_max") and ta + hot * rth > float(m["tj_max"]) >= ta + sure * rth:
                add("REVIEW", name, "both-legs-heat", f"{ref} may reach {ta + hot * rth:.0f} C ({hot:.2f} W) of {float(m['tj_max']):g} C while V_in is within 10 % of V_out and both legs switch")
    over = float(b.get("overshoot_v") or 0.0)
    if b.get("overshoot_v") is None:
        add("REVIEW", name, "ringing-unbounded", "no overshoot_v given: the switch nodes are judged without ringing")
    if not transistors(leg):
        limit(add, name, "iout-max", f"{ic} output", i_c, float(p["iout_max"]), "A")
        if p.get("vsw_max") is None:
            add("MISSING", name, "missing-vsw", f"{ic}: vsw_max (switch-pin rating) is needed; the switch nodes swing to {max(hi, vmax):g} V")
        else:
            limit(add, name, "switch-voltage", f"{ic} switch nodes", max(hi, vmax) + over, float(p["vsw_max"]), "V")
    for place in PLACES:
        carried = max(x[1] * math.sqrt(duties(v, w)[place]) for x, (v, w) in zip(seen, spots))
        for ref in leg[place]:
            m = _node_limits(g, ref, "half_bridge")
            limit(add, name, "vds-max", f"{ref} V_DS", (hi if place.startswith("in") else vmax) + over, float(m["vds_max"]), "V")
            if m.get("vgs_max") and b.get("vgs_drive_v") is not None:
                limit(add, name, "vgs-overvoltage", f"{ref} V_GS drive", float(b["vgs_drive_v"]), float(m["vgs_max"]), "V")
            if m.get("i_max_a"):
                limit(add, name, "fet-current", f"{ref} RMS current", carried * share(g, b, len(leg[place])), float(m["i_max_a"]), "A")
    rms = {"in": 0.0, "out": 0.0}
    for v, w in spots:
        on, d_i = duties(v, w), ripple(v, w, l_min, f_min)
        i_l = buck_boost_point(g, b, i_c, v, w)["i_l"]
        if v > w:
            now = {"in": math.sqrt(on["in_hi"] * (on["in_lo"] * i_l * i_l + d_i * d_i / 12.0)), "out": d_i / math.sqrt(12.0)}
        else:
            now = {"in": d_i / math.sqrt(12.0), "out": math.sqrt(on["out_hi"] * (on["out_lo"] * i_l * i_l + d_i * d_i / 12.0))}
        rms = {k: max(rms[k], now[k]) for k in rms}
    for side in ("in", "out"):
        if caps := rated_caps(net := g.resolve_net(str(b[side]))):
            limit(add, name, "cap-ripple-current", f"{short(net)} {side}put cap RMS", rms[side], sum(caps), "A")


def buck_boost_dynamics(g: BoardGraph, b: dict[str, Any], i_c: float, i_pk: float, nom_cap_f: float, add) -> None:
    """C5: output ripple on both sides of V_out, start-up current, right-half-plane zero."""
    from bg_checks import _block_v_range
    from bg_physics import _check_min_cout, _output_capacitance_f, ripple_pp
    from board_graph import parse_range
    name, ic = b["name"], b["ic"]
    leg, p, q, henry = _stage(g, b)
    (lo, hi), (vmin, vmax) = _block_v_range(g, str(b["in"])), _block_v_range(g, str(b["out"]))
    f_lo, f_hi = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")
    f_min, l_min = f_lo * 1e3 * (0.85 if f_lo == f_hi else 1.0), henry * (1.0 - float(q.get("tol", 0.2)))
    out_net = g.resolve_net(str(b["out"]))
    c_eff, esr = _output_capacitance_f(g, b, out_net, f_min)
    if c_eff <= 0:
        add("VIOLATION", name, "no-output-cap", f"no effective output capacitor >= 1 uF on {short(out_net)}")
        return
    worst = (0.0, lo)
    for v, w in ((v, w) for w in dict.fromkeys((vmin, vmax)) for v in _sweep(lo, hi, w)):
        d_i = ripple(v, w, l_min, f_min)
        if v < w:  # the capacitor alone feeds the load while the lower output switch is on
            mv = 1e3 * (i_pk * (1.0 - v / w) / (f_min * c_eff) + (buck_boost_point(g, b, i_pk, v, w)["i_l"] + d_i / 2.0) * esr)
        else:
            mv = ripple_pp(1e3 * d_i / (8.0 * f_min * c_eff), 1e3 * d_i * esr)
        worst = max(worst, (mv, v))
    limit = float(b.get("ripple_max_mv") or 10.0 * vmax)
    if b.get("ripple_max_mv") is None:
        g.assume("buck-boost-ripple-1pct", "buck-boost ripple limit defaults to 1% of V_out unless ripple_max_mv is given")
    add("VIOLATION" if worst[0] > limit else "REVIEW" if worst[0] > 0.8 * limit else "INFO", name, "buck-boost-ripple", f"output ripple {worst[0]:.1f} mV of {limit:g} mV at V_in={worst[1]:g} V")
    _check_min_cout(g, b, out_net, add)
    if lo < vmax and i_pk > 0:
        zero = vmin / i_pk * (lo / vmax) ** 2 / (2.0 * math.pi * henry) / 1e3
        add("INFO", name, "boost-rhp-zero", f"right-half-plane zero at {zero:.1f} kHz: loop crossover must stay well below it")
    if not p.get("t_ss_ms"):
        add("REVIEW", name, "startup-unknown", f"{ic}: t_ss_ms (soft-start time) is not given, so the start-up current into {1e6 * nom_cap_f:.0f} uF was not judged")
        return
    charge = nom_cap_f * vmax / (float(p["t_ss_ms"]) / 1e3)
    load = float(b.get("startup_load_a", i_c))
    at = lambda amps: max(1.0, vmax / lo) * amps + ripple(lo, vmax, l_min, f_min) / 2.0
    cap = min(float(p["ilim_min"]), float(q["isat_a"]))
    if at(charge + load) > cap:
        add("REVIEW" if b.get("startup_load_a") is None and at(charge) <= cap else "VIOLATION", name, "startup-inrush",
            f"start-up peak {at(charge + load):.2f} A in {leg['coil']} ({1e6 * nom_cap_f:.0f} uF in {float(p['t_ss_ms']):g} ms + load + ripple/2) exceeds {cap:.2f} A")
