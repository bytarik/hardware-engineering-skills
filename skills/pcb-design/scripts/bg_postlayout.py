#!/usr/bin/env python3
"""Check C7: PCB Parasitic Back-Annotation (resistance, via sharing, loop L*di/dt) & Single-Fault FMEA for board_graph.py.

Stdlib only; integrates copper_solver.py and pcb_audit.py directly onto the canonical BoardGraph.
"""
from __future__ import annotations

import math
import os
import re
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from typing import TYPE_CHECKING, Any

from bg_buckboost import COIL_TYPES, behind_shunt, buck_boost_legs, shunts, transistors
from bg_checks import _block_v_range, _pin_spec_for, led_amps, same_moment_dv, solve_linear_mna, solve_power_network
from netlist_rules import Uncheckable, is_ground, ohms, short

if TYPE_CHECKING:
    from board_graph import BoardGraph, CheckSummary


# Copper resistivity at 25 C (Ohm * mm^2 / mm) adjusted conservatively to ~55 C operating copper (~1.12x)
RHO_CU_OHM_MM = 1.724e-5 * 1.12
POUR_CELLS = 15000  # a few seconds per pour in plain Python


def _estimate_loop_inductance_nh(board: Any, pin_names: list[str]) -> tuple[float, float] | None:
    """Estimate parasitic switching loop inductance (nH) from closed pad-center polygon perimeter on the PCB."""
    coords: list[tuple[float, float]] = []
    for tok in pin_names:
        if "." not in tok:
            return None
        ref, pnum = tok.split(".", 1)
        fp = board.footprints.get(ref)
        if fp is None:
            return None
        hits = [p for p in fp.pads if p.num == pnum]
        if not hits:
            return None
        coords.append((hits[0].wx, hits[0].wy))
    if len(coords) < 2:
        return None
    return _loop_nh(board, coords)


def _loop_nh(board: Any, coords: list[tuple[float, float]]) -> tuple[float, float]:
    """(nH, mm) of the closed polygon through these points."""
    perim = sum(math.dist(coords[i], coords[i - 1]) for i in range(len(coords)))
    # Conservative planar loop inductance: ~0.5 nH/mm on 4+ layer board with adjacent plane, ~0.8 nH/mm on 2-layer
    nh_per_mm = 0.5 if len(board.copper_layers) >= 4 else 0.8
    return perim * nh_per_mm, perim


def _converter_loop(g: BoardGraph, board: Any, b: dict[str, Any]) -> tuple[float, float, str] | None:
    """Smallest hot loop of a buck (input capacitor) or boost (output capacitor): (nH, mm, capacitor)."""
    from board_graph import parse_si
    rail = g.resolve_net(str(b["in" if b["type"] == "buck" else "out"]))
    at = lambda ref, want: [(p.wx, p.wy) for p in board.footprints[ref].pads if p.net and want(p.net)] if ref in board.footprints else []
    on_rail = lambda n: n == rail
    live = [[xy] for xy in at(b["ic"], on_rail)]
    if b["type"] == "boost" and (coil := g.coil_of(b)):  # a separate rectifier carries the current, whatever senses V_out
        sw = at(b["ic"], lambda n: n == coil[1])
        diode = [[min(sw, key=lambda q: math.dist(q, xy)), xy, k] for t in g.nets[coil[1]].terminals if g.nodes[t.ref].is_a("D") and sw for xy in at(t.ref, lambda n: n == coil[1]) for k in at(t.ref, on_rail)]
        live = diode or live
    grounds = at(b["ic"], g.is_gnd_net)
    best = None
    for t in g.nets[rail].terminals:
        cn = g.nodes[t.ref]
        if cn.is_a("C") and (parse_si(cn.value, "F") or 0.0) >= 47e-9 and live and grounds:
            hot, cold = at(t.ref, on_rail), at(t.ref, g.is_gnd_net)
            for way in live:
                for c1 in hot:
                    for c2 in cold:
                        gnd = min(grounds, key=lambda q: math.dist(q, c2) + math.dist(q, way[0]))
                        nh, mm = _loop_nh(board, [c2, gnd, *way, c1])
                        if best is None or nh < best[0]:
                            best = (nh, mm, t.ref)
    return best


# Spacing of bare component leads / soldered pads and of tracks under solder mask only.
# NOTE: SOLDERED_MM and MASKED_MM (IPC-2221C rows A7 and B4) come from a third-party reference
# (pcb-toolkit's spacing table), NOT the official IPC-2221C document. Verify against the official
# standard before using these numbers for certification. Upper voltage -> mm; above 500 V add 0.00305 mm/V.
SOLDERED_MM = ((50.0, 0.40), (100.0, 0.50), (300.0, 0.80), (500.0, 1.50))
MASKED_MM = ((100.0, 0.30), (300.0, 0.80), (500.0, 1.60))


def _min_hv_clearance_mm(v_peak: float, inner: bool, kinds: str = "TP") -> tuple[float, float]:
    """Return (violation_mm, review_mm) for two copper items; kinds holds T (track), V (via), or P (pad) for each."""
    from pcb_calc import _ipc2221b_spacing
    table = lambda rows: next((mm for top, mm in rows if v_peak <= top), rows[-1][1] + 0.00305 * (v_peak - 500.0))
    b1, b2, _, b4 = _ipc2221b_spacing(v_peak)
    if inner:
        return b1, 1.25 * b1
    if kinds == "PP":
        pads = max(table(SOLDERED_MM), b2 if v_peak >= 150.0 else 0.0)
        return pads, max(b2, pads)
    if "P" in kinds:  # one bare edge: bare-copper spacing decides from 150 V, below that it asks for a look
        return (b2, 1.25 * b2) if v_peak >= 150.0 else (max(0.40 if v_peak >= 60.0 else 0.15, b4), b2)
    return b4, max(b4, b2 if "V" in kinds else table(MASKED_MM))  # the file does not say whether a via is covered


Piece = tuple[list[tuple[float, float]], float]  # points and rounding radius: one point is a disc, two a track, more a polygon


def _pieces_gap(a: Piece, b: Piece) -> float:
    """Edge-to-edge distance of two copper pieces; negative or zero when they touch."""
    from pcb_audit import _in_poly, _pt_seg_dist
    (pa, ra), (pb, rb) = a, b
    if (len(pa) > 2 and _in_poly(pa, *pb[0])) or (len(pb) > 2 and _in_poly(pb, *pa[0])):
        return -ra - rb
    edges = lambda p: list(zip(p, p[1:] + p[:1])) if len(p) > 2 else [(p[0], p[-1])]
    side = lambda o, p, q: (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])
    best = math.inf
    for p, q in edges(pa):
        for u, v in edges(pb):
            if side(p, q, u) * side(p, q, v) < 0 and side(u, v, p) * side(u, v, q) < 0:
                return -ra - rb
            best = min(best, _pt_seg_dist(*p, *u, *v)[0], _pt_seg_dist(*q, *u, *v)[0], _pt_seg_dist(*u, *p, *q)[0], _pt_seg_dist(*v, *p, *q)[0])
    return best - ra - rb


def _shape_gap(a: list[Piece], b: list[Piece]) -> float:
    return min(_pieces_gap(x, y) for x in a for y in b)


def via_rise_between_pours(amps: float, drill_mm: float, loss_w: float, others_mm: list[float], area_mm2: float, pour_mm: float = 0.07, length_mm: float = 1.6, plate_mm: float = 0.018, one_end: bool = False) -> float:
    """Rise in C above the air of the busiest barrel, when pours at both ends carry its heat away together with that of its neighbours.

    Copper at 80 C. The barrel: P L / (8 k A), a bar heated evenly and held at both ends, or four times that when only one end
    leads to enough copper (one_end). The pour: a disc of its real area, where
    each via adds P ln(R / distance) / (2 pi k t), and the heat of all of them leaves to air at 10 W/m2K on both faces. Current
    that narrows from the pour into the hole heats it too. Neighbours are taken as hard-working as the busiest via, until all of
    them together make the loss_w that the copper solution found for the whole net.
    """
    section, k, rho = math.pi * (drill_mm + plate_mm) * plate_mm, 0.385, 2.13e-5
    area_mm2 = min(area_mm2, 2.0 * math.pi * k * pour_mm / 1e-5)  # copper further out stays cold and helps no more: 73 mm for 70 um
    r0, edge = drill_mm / 2.0, max(math.sqrt(area_mm2 / math.pi), drill_mm)
    watts = amps * amps * (rho * length_mm / section + 2.0 * rho * math.log(max(edge / r0, 1.0)) / (math.pi * pour_mm))
    near = sorted(others_mm)[:max(0, math.ceil(loss_w / max(watts, 1e-12)) - 1)]
    spread = sum(math.log(max(edge / max(x, r0), 1.0)) for x in [r0, *near]) / (2.0 * math.pi * k * pour_mm)
    return watts * (length_mm / ((2.0 if one_end else 8.0) * k * section) + spread + (1 + len(near)) / (2.0 * 1e-5 * area_mm2))


def _pours_at(board: Any, net: str, x: float, y: float) -> dict[str, tuple[float, list[tuple[float, float]]]]:
    """{layer: (area, outline)} of the filled pours of a net that a via at x, y joins."""
    from pcb_audit import _in_poly
    size = lambda pts: abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, pts[1:] + pts[:1]))) / 2.0
    found: dict[str, tuple[float, list[tuple[float, float]]]] = {}
    for z in board.zones:
        for layer, pts in z.polygons if z.net == net else []:
            if _in_poly(pts, x, y) and size(pts) > found.get(layer, (0.0, []))[0]:
                found[layer] = (size(pts), pts)
    return found


def _via_rise(board: Any, net: str, x: float, y: float, drill: float, amps: float, loss_w: float, oz: tuple[float, float]) -> float | None:
    """Rise of a via that joins pours on two layers; None when it does not, or when its current density is beyond any such estimate."""
    from pcb_audit import _in_poly
    pours = _pours_at(board, net, x, y)
    if len(pours) < 2 or amps / (math.pi * (drill + 0.018) * 0.018) > 200.0:
        return None
    area, outline = max(pours.values(), key=lambda p: p[0])
    others = [d for v in board.vias if v.net == net and 0.01 < (d := math.dist((v.x, v.y), (x, y))) and _in_poly(outline, v.x, v.y)]
    wide = [layer for layer, (size, _) in pours.items() if size >= 0.25 * area]  # a small island at one end cools nothing
    copper = sum(0.0348 * oz[0 if layer in ("F.Cu", "B.Cu") else 1] for layer in wide)
    return via_rise_between_pours(amps, drill, loss_w, others, area, copper, one_end=len(wide) < 2)


def _hv_nets(g: BoardGraph) -> dict[str, tuple[float, float, float | None]]:
    """Nets that can reach 30 V: declared, solved, and switch nodes, which swing to the input rail. net -> (v_lo, v_hi, own clearance)."""
    span: dict[str, tuple[float, float]] = {}

    def widen(net: str, lo: float, hi: float) -> None:
        old = span.get(net, (lo, hi))
        span[net] = (min(lo, old[0]), max(hi, old[1]))

    for nname, nn in g.nets.items():
        if nn.v_range is not None:
            widen(nname, *nn.v_range)
    for c in (getattr(g, "solution", {}) or {}).get("corners", {}).values():
        for nname, v in c["mna_volts"].items():
            widen(nname, v, v)
    for b in g.blocks:
        if not b.get("in") or b["type"] not in ("buck", "boost", "buck_boost", "half_bridge", "three_phase_bridge"):
            continue
        if b["type"] == "buck_boost":
            try:
                for net, side in zip((g.coil_of(b) or ("",))[1:], ("in", "out")):
                    for near in behind_shunt(g, net):
                        widen(near, 0.0, _block_v_range(g, str(b[side]))[1])
            except Uncheckable:
                pass
            continue
        rail = str(b["out"] if b["type"] == "boost" else b["in"])
        try:
            top = _block_v_range(g, rail)[1]
        except Uncheckable:
            continue
        if hit := g.coil_of(b):
            widen(hit[1], 0.0, top)
        highs = [b["high"]] if b.get("high") else list(b.get("high_fets") or [])
        lows = [b["low"]] if b.get("low") else list(b.get("low_fets") or [])
        # Two FETs in one package share every net, so there the pin name has to tell the phase node
        mid = re.compile(r"(SW|VSW|PH|PHASE|LX|S1|D2|S1/?D2|D2/?S1)\d*", re.I) if set(highs) & set(lows) else None
        nets_of = lambda refs: {p.net for r in refs if r in g.nodes for p in g.nodes[r].pins.values() if mid is None or mid.fullmatch(p.fn)}
        for net in nets_of(highs) & nets_of(lows):
            if not g.is_gnd_net(net) and net != g.resolve_net(rail):
                widen(net, 0.0, top)
    out = {}
    lowest, highest = min([0.0] + [v[0] for v in span.values()]), max([0.0] + [v[1] for v in span.values()])
    for net, (lo, hi) in span.items():
        cfg = (g.spec.get("nets") or {}).get(g.nets[net].short_name) or (g.spec.get("nets") or {}).get(net)
        own = float(cfg["clearance_min_mm"]) if isinstance(cfg, dict) and cfg.get("clearance_min_mm") is not None else None
        if not g.is_gnd_net(net) and (max(hi - lowest, highest - lo if lo < 0 else 0.0) >= 30.0 or own is not None):
            out[net] = (lo, hi, own)
    return out


def _check_hv_clearance(g: BoardGraph, board: Any, add) -> int:
    """Measure copper-to-copper distance of every net that can reach 30 V, against the IPC-2221B spacing for that voltage."""
    from pcb_audit import _via_layer_set

    hv_nets = _hv_nets(g)
    if not hv_nets:
        return 0
    corners = (getattr(g, "solution", {}) or {}).get("corners", {})
    swinging = {n for n in hv_nets if g.nets[n].v_range is None and not any(n in c["mna_volts"] for c in corners.values())}

    def volts_between(net_a: str, net_b: str) -> float:
        """Largest |V(a) - V(b)| at one moment; rails tied by a fuse or diode differ by little although both are high."""
        if net_a not in swinging and net_b not in swinging and (apart := same_moment_dv(g, net_a, net_b)) is not None:
            return apart
        lo, hi, _ = hv_nets[net_a]
        if net_b in hv_nets:
            olo, ohi = hv_nets[net_b][:2]
        else:
            olo, ohi = (g.nets[net_b].v_range if net_b in g.nets and g.nets[net_b].v_range else None) or (0.0, 0.0)  # unknown net: may sit at GND
        return max(abs(hi - olo), abs(ohi - lo))

    cell = 2.5
    grid: dict[tuple[str, int, int], list[int]] = defaultdict(list)
    items: list[tuple[str, tuple[str, ...], list[Piece], str, str]] = []  # net, layers, shape, footprint ref ("" track, "+" via), label
    for s in board.segments:
        items.append((s.net, (s.layer,), [([(s.x1, s.y1), (s.x2, s.y2)], s.width / 2.0)], "", f"track ({s.x1:.1f},{s.y1:.1f})"))
    for v in board.vias:
        items.append((v.net, tuple(_via_layer_set(v, board.copper_layers)), [([(v.x, v.y)], v.size / 2.0)], "+", f"via ({v.x:.1f},{v.y:.1f})"))
    for fp in board.footprints.values():
        for p in fp.pads:
            items.append((p.net, tuple(x for x in p.layers if x in board.copper_layers), p.outline, p.ref, f"{p.ref}.{p.num} ({p.wx:.1f},{p.wy:.1f})"))

    def box(shape: list[Piece], grow: float) -> tuple[int, int, int, int]:
        xs = [x + d * (r + grow) for pts, r in shape for x, _ in pts for d in (-1, 1)]
        ys = [y + d * (r + grow) for pts, r in shape for _, y in pts for d in (-1, 1)]
        return tuple(int(math.floor(q / cell)) for q in (min(xs), max(xs), min(ys), max(ys)))

    for k, (_, layers, shape, _, _) in enumerate(items):
        x0, x1, y0, y1 = box(shape, 0.0)
        for lyr in layers:
            for gx in range(x0, x1 + 1):
                for gy in range(y0, y1 + 1):
                    grid[lyr, gx, gy].append(k)

    span = max(v[1] for v in hv_nets.values()) - min([0.0] + [v[0] for v in hv_nets.values()])
    widest = max(_min_hv_clearance_mm(span, False, k)[1] for k in ("PP", "TP", "TT"))
    worst: dict[tuple[str, str, str], tuple[float, float, float, float, str]] = {}  # the third key is the chip whose pins leave no more room
    chip_pairs: dict[tuple[str, str], list[tuple[float, str, Any, Any]]] = {}

    def at_chip(net_a: str, shape_a: list[Piece], net_b: str, shape_b: list[Piece], layer: str, gap: float, need: float) -> str:
        """The chip whose own pins on these nets are no further apart than `gap`, when both pieces of copper lie at those pins (1 mm) and come this close only there."""
        if (net_a, net_b) not in chip_pairs:
            chip_pairs[net_a, net_b] = [(_shape_gap(a.outline, b.outline), ref, a, b) for ref, fp in board.footprints.items() if len(fp.pads) > 2 and fp.letter in ("U", "Q")
                                        for a in fp.pads if a.net == net_a for b in fp.pads if b.net == net_b and set(a.layers) & set(b.layers)]
        def leaving(shape: list[Piece], pin: Any) -> list[Piece]:
            """The part of a track that is more than 2 mm away from the pin: there it could have been drawn further apart."""
            out = []
            for pts, r in shape if len(shape) == 1 and len(shape[0][0]) == 2 else []:
                (x1, y1), (x2, y2) = pts
                steps = [(x1 + (x2 - x1) * k / 40, y1 + (y2 - y1) * k / 40) for k in range(41)]
                far = [_shape_gap([([p], r)], pin.outline) > 2.0 for p in steps]
                out += [([p, q], r) for p, q, u, v in zip(steps, steps[1:], far, far[1:]) if u and v]
            return out

        for apart, ref, a, b in chip_pairs[net_a, net_b]:
            if apart <= gap + 1e-3 and layer in a.layers and layer in b.layers and _shape_gap(shape_a, b.outline) <= 1.0 and _shape_gap(shape_b, a.outline) <= 1.0:
                if not any(_shape_gap([p], other) < need - 1e-6 for shape, pin, other in ((shape_a, a, shape_b), (shape_b, b, shape_a)) for p in leaving(shape, pin)):
                    return f"{ref}, pins {apart:.3f} mm apart"
        return ""

    done: set[tuple[int, int, bool]] = set()
    for k, (net, layers, shape, ref, label) in enumerate(items):
        if net not in hv_nets:
            continue
        reach = max(hv_nets[net][2] or 0.0, widest)
        x0, x1, y0, y1 = box(shape, reach)
        for lyr in layers:
            inner = lyr not in ("F.Cu", "B.Cu")
            near = {m for gx in range(x0, x1 + 1) for gy in range(y0, y1 + 1) for m in grid.get((lyr, gx, gy), ())}
            for m in near:
                other, _, oshape, oref, olabel = items[m]
                if not other or other == net or (ref not in ("", "+") and ref == oref) or (min(k, m), max(k, m), inner) in done:
                    continue  # pins of one package: their spacing is the part maker's rating, not a layout choice
                done.add((min(k, m), max(k, m), inner))
                dv = volts_between(net, other)
                own = max(hv_nets[net][2] or 0.0, hv_nets[other][2] or 0.0 if other in hv_nets else 0.0)
                if dv < 30.0 and not own:
                    continue
                viol, rev = (0.0, 0.0) if dv < 30.0 else _min_hv_clearance_mm(dv, inner, "".join("T" if x == "" else "V" if x == "+" else "P" for x in (ref, oref)))
                viol, rev = max(viol, own), max(rev, own)  # a clearance asked for a net can only add to the one its voltage needs
                gap = _shape_gap(shape, oshape)
                pair = (min(net, other), max(net, other), at_chip(net, shape, other, oshape, lyr, gap, viol) if gap < viol - 1e-6 else "")
                if gap < rev and (pair not in worst or gap - viol < worst[pair][0] - worst[pair][1]):
                    worst[pair] = (gap, viol, rev, dv, f"{lyr}: {label} to {olabel}")

    close = []
    at_pins = []
    for (na, nb, chip), (gap, viol, rev, dv, where) in sorted(worst.items(), key=lambda x: x[1][0] - x[1][1]):
        text = f"{short(na)} to {short(nb)} (dV={dv:g} V): {max(gap, 0.0):.3f} mm"
        if gap < viol - 1e-6 and chip:
            at_pins.append(f"{text} at {chip}")
        elif gap < viol - 1e-6:
            add("VIOLATION", "board", "hv-clearance", f"{text} < {viol:g} mm clearance ({where})")
        else:
            close.append((text, rev, where))
    if at_pins:
        add("REVIEW", "board", "hv-pin-pitch", f"{len(at_pins)} net pair(s) are as close as the pins of their chip allow; coat them, or check that the maker rates those pins for it: {'; '.join(at_pins[:4])}")
    if close:  # a dense 48 V board has dozens of these, and one decision (coating, pollution degree) answers them all
        add("REVIEW", "board", "hv-clearance-uncoated", f"{len(close)} net pair(s) are closer than bare copper should be at their voltage; confirm coating and pollution degree. Closest: "
            + "; ".join(f"{text} of {rev:g} mm ({where})" for text, rev, where in close[:4]))
    if board.zones:
        add("REVIEW", "board", "hv-pours", f"distance from filled pours to {len(hv_nets)} net(s) of 30 V or more is not measured here; give those nets a net class with this clearance and run DRC")
    return len(hv_nets)


def _phase_jobs(g: BoardGraph, b: dict[str, Any], add) -> list[tuple[str, str, list[str], list[tuple[list[str], float]], float]]:
    """Copper from the bridge transistors to the motor connector, through an in-line shunt or coil."""
    amps, jobs = float(b.get("current_a") or 0.0), []
    highs, lows = b.get("high_fets") or [b.get("high")], b.get("low_fets") or [b.get("low")]
    power = lambda side: {p.net for r in side if r in g.nodes for p in g.nodes[r].pins.values() if not re.fullmatch(r"G\d?|GATE\d?|G[HL]\d?", p.fn, re.I)}
    mids = power(highs) & power(lows)
    for net in sorted(n for n in mids if not g.is_gnd_net(n) and n != g.resolve_net(str(b["in"]))):
        starts = [(tag, [q for r in side if r in g.nodes for q in g.nodes[r].pins_on(net)]) for tag, side in (("", highs), (" (low side)", lows))]
        seen = {net}
        while starts:
            ends, onward, after = [], None, None
            for t in g.nets[net].terminals:
                cn = g.nodes[t.ref]
                if cn.is_a("J"):
                    ends += cn.pins_on(net)
                elif len({p.net for p in cn.pins.values()}) == 2 and (cn.is_a("L") or cn.is_a("F") or (cn.is_a("R") and (rv := ohms(cn.value)) is not None and rv <= 0.1)) and (nxt := cn.other_nets(net)[0]) not in seen and not g.is_gnd_net(nxt):
                    onward, after = cn, nxt
            ends = sorted(set(ends)) or (onward.pins_on(net) if onward else [])
            if not ends:
                add("REVIEW", b["name"], "copper-load", f"no connector, shunt or coil found on {short(net)}; the copper of this phase is not judged")
                break
            jobs += [(b["name"] + tag, net, src, [(ends, amps)], 1.0) for tag, src in starts if src and amps > 0]
            if not onward:
                break
            starts, net = [("", onward.pins_on(after))], after
            seen.add(net)
    return jobs


def _copper_jobs(g: BoardGraph, selected: list[dict[str, Any]], add) -> list[tuple[str, str, list[str], list[tuple[list[str], float]], float]]:
    """Every rail and switch node that carries a solved current: (block, net, feeding pads, [(consumer pads, amps)], peak/continuous)."""
    from bg_checks import NO_DRAW
    sol = getattr(g, "solution", {}) or {}
    cont, peak = sol.get("amps_cont", {}), sol.get("amps_peak", {})
    names = {b["name"] for b in selected}
    surge = lambda net: max(1.0, peak.get(net, 0.0) / cont[net]) if cont.get(net) else 1.0
    jobs = [j for b in selected if b["type"] in ("half_bridge", "three_phase_bridge") for j in _phase_jobs(g, b, add)]
    feeds: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for sname, sdata in g.supplies.items():
        net = g.resolve_net(sname)
        if sdata.get("connector") in g.nodes:
            feeds[net].append(("board", g.nodes[sdata["connector"]].pins_on(net)))
        else:
            add("REVIEW", "board", "copper-source", f"supplies.{sname} names no connector: copper from the board input is not judged")
    for b in g.blocks:
        hit = g.coil_of(b) if b["type"] in COIL_TYPES else None
        leg = buck_boost_legs(g, b) if b["type"] == "buck_boost" else None
        maker = (hit[0] if hit and b["type"] == "buck" else b.get("ic") or b.get("part") or b.get("l"))
        if b.get("out") and maker in g.nodes and b["type"] not in NO_DRAW:
            net = g.resolve_net(str(b["out"]))
            makers = leg["out_hi"] if transistors(leg) else g.twins(b) if b.get("part") == maker else [maker]
            feeds[net].append((b["name"], [q for r in makers if r in g.nodes for q in g.nodes[r].pins_on(net)]))
        if hit and b["name"] in names:
            amps = max(cont.get(g.resolve_net(str(b["out"])), 0.0), float(b.get("current_a") or 0.0))
            if b["type"] in ("boost", "buck_boost"):
                lo = _block_v_range(g, str(b["in"]))[0]
                amps *= max(_block_v_range(g, str(b["out"]))[1] / max(0.85 * lo, 1e-3), 1.0)
            if amps > 0 and leg:
                for node, refs in ((hit[1], leg["in_hi"]), (hit[2], leg["out_hi"])):
                    if coil := g.nodes[hit[0]].pins_on(node) or [q for r in shunts(g, node) for q in g.nodes[r].pins_on(node)]:
                        jobs.append((b["name"], node, [q for r in refs or [b["ic"]] for q in g.nodes[r].pins_on(node)], [(coil, amps)], surge(g.resolve_net(str(b["out"])))))
            elif amps > 0:
                jobs.append((b["name"], hit[1], g.nodes[b["ic"]].pins_on(hit[1]), [(g.nodes[hit[0]].pins_on(hit[1]), amps)], surge(g.resolve_net(str(b["out"])))))
    sides = sol.get("corners", {})
    for net, sources in feeds.items():
        wants: list[tuple[list[str], float]] = []
        for b in g.blocks:
            if not b.get("in") or b["type"] in NO_DRAW or g.resolve_net(str(b["in"])) != net:
                continue
            if b.get("out") and b["type"] not in ("half_bridge", "three_phase_bridge"):
                out_i = max(cont.get(g.resolve_net(str(b["out"])), 0.0), float(b.get("current_a") or 0.0))
                v_in = min((c["volts"].get(net, 0.0) for c in sides.values()), default=0.0) or _block_v_range(g, net)[0]
                amps = out_i * _block_v_range(g, str(b["out"]))[1] / (0.85 * v_in) if b["type"] in COIL_TYPES else out_i
            elif b["type"] == "led":
                amps = led_amps(g, b, _block_v_range(g, net)[1]) * float(b.get("duty", 1.0))
            else:
                amps = float(b.get("bus_current_a", b.get("current_a")) or 0.0)
            hit = g.coil_of(b) if b["type"] == "boost" else None
            tops = buck_boost_legs(g, b) if b["type"] == "buck_boost" else None
            refs = [hit[0]] if hit else tops["in_hi"] if tops and tops["in_hi"] else g.twins(b) if b.get("part") else [b.get("ic") or b.get("l") or b.get("high")] if b["type"] != "three_phase_bridge" else list(b.get("high_fets") or [])
            if not any(refs):
                members = [r for r in sorted(g.block_members(b)) if r in g.nodes]
                refs = [r for r in members if any(p.net == net and p.kicad_type.startswith("power_in") for p in g.nodes[r].pins.values())] or [r for r in members if g.nodes[r].pins_on(net)]
            refs = [r for r in refs if r in g.nodes and g.nodes[r].pins_on(net)]
            if amps > 0 and not refs:
                add("REVIEW", b["name"], "copper-load", f"no pad known for this load on {short(net)}; its copper is not judged")
            elif amps > 0:
                if len(refs) > 1:
                    g.assume(f"{b['name']}:even-split", f"'{b['name']}' splits its current evenly over {len(refs)} parts")
                wants += [(g.nodes[r].pins_on(net), amps / len(refs)) for r in refs]
        for bname, src in sources:  # OR-ed sources: each one must be able to carry the whole rail
            users = []
            for pads, amps in wants:
                if set(pads) & set(src):
                    continue
                twin = next((k for k, (have, _) in enumerate(users) if set(have) & set(pads)), None)
                if twin is None:
                    users.append((pads, amps))
                else:  # two blocks drawing through the same pads are one load for the copper
                    users[twin] = (sorted(set(users[twin][0]) | set(pads)), users[twin][1] + amps)
            if src and users and (bname in names or (bname == "board" and len(names) == len(g.blocks))):
                jobs.append((bname, net, src, users, surge(net)))
    return jobs


def _check_board_matches_netlist(g: BoardGraph, board: Any, add) -> None:
    """All copper results are about the wrong circuit when the board was not updated from this netlist."""
    from pcb_audit import SKIP_BBOX_RE
    all_parts = {**{r: c for r, c in g.nodes.items() if "@" not in r}, **getattr(g, "arrays", {}), **getattr(g, "unfitted", {})}
    drawn: dict[tuple[str, str], set[str]] = defaultdict(set)  # two parts called REF** share their pin numbers
    for n, nn in g.nets.items():
        for t in nn.terminals:
            drawn[t.ref, t.pin].add(n)
    wrong = []
    missing_pads = []
    wrong_on: list[tuple[str, str]] = []
    schematic = {(r, n): p.net for r, cn in all_parts.items() for n, p in cn.pins.items()}
    on_board: dict[str, set[tuple[str, str]]] = defaultdict(set)
    footprints = [(r, f) for r, fp in board.footprints.items() for f in (fp, *(getattr(board, "twins", None) or {}).get(r, ()))]
    for r, fp in footprints:
        for p in fp.pads:
            if (r, p.num) in schematic:
                on_board[p.net].add((r, p.num))
    dnp_pcb_only = []
    dnp_sch_only = []
    copies: dict[str, list[Any]] = defaultdict(list)
    for ref, fp in footprints:
        copies[ref].append(fp)
    for ref, same in copies.items():
        if ref in all_parts:
            cn = all_parts[ref]
            marks = {"dnp" in (getattr(f, "attrs", set()) or set()) for f in same}
            pcb_dnp = marks == {True}
            if cn.dnp and True not in marks:
                dnp_sch_only.append(ref)
            elif not cn.dnp and pcb_dnp:
                dnp_pcb_only.append(ref)
            pad_nums = {p.num for f in same for p in f.pads}
            for p in (p for f in same for p in f.pads):
                pin = cn.pins.get(p.num)
                if pin and pin.net != p.net and p.net not in drawn[ref, p.num] and not (not p.net and pin.net.lower().startswith("unconnected")):
                    wrong_on.append((p.net, f"{ref}.{p.num} ({g.sheet_short(p.net) or 'no net'} on the board, {g.sheet_short(pin.net)} in the schematic)"))
            for pnum, pin in cn.pins.items():
                if not pin.net.lower().startswith("unconnected") and pin.kicad_type != "no_connect" and pnum not in pad_nums:
                    missing_pads.append(f"{ref}.{pnum}")
    for (ref, num), nets in drawn.items():  # several parts with one name: each net that the schematic gives this pin must have a pad
        if len(nets) > 1 and ref in board.footprints:
            wrong += [f"{ref}.{num} (no pad on {g.sheet_short(n)}, where the schematic has one)" for n in sorted(nets - {p.net for f in copies[ref] for p in f.pads if p.num == num}) if not n.lower().startswith("unconnected")]
    renamed = {n for n in on_board if n and n not in g.nets and len(sch := {schematic.get(x) for x in on_board[n]}) == 1 and None not in sch
               and {x for x, net in schematic.items() if net == next(iter(sch)) and x[0] in board.footprints} == on_board[n]}
    for net, text in wrong_on:
        if net not in renamed:
            wrong.append(text)
    if renamed:  # the same pins are joined, only the name differs
        add("REVIEW", "board", "net-renamed", f"{len(renamed)} net(s) join the same pins under another name than in the schematic (run Update PCB from Schematic): {', '.join(sorted(g.sheet_short(n) for n in renamed)[:5])}")
    absent = sorted(r for r, cn in {**g.nodes, **getattr(g, "arrays", {})}.items() if "@" not in r and cn.pins and cn.footprint and not getattr(cn, "exclude_from_board", False) and r not in board.footprints)
    extras = []
    for ref, fp in sorted(board.footprints.items()):
        if ref in all_parts or not fp.pads:
            continue
        fp_attrs = getattr(fp, "attrs", set()) or set()
        if "board_only" in fp_attrs or SKIP_BBOX_RE.match(ref):
            continue
        if re.search(r"fiducial|mounting.?hole|logo|graphic", (fp.lib_id or "").lower()):
            continue
        extras.append(ref)
    if wrong:
        add("VIOLATION", "board", "board-netlist-mismatch", f"{len(wrong)} pad(s) differ: {', '.join(sorted(wrong)[:5])}")
    if missing_pads:
        add("VIOLATION", "board", "missing-pad", f"{len(missing_pads)} schematic pin(s) have no matching PCB pad: {', '.join(sorted(missing_pads)[:8])}")
    if absent:
        add("VIOLATION" if any(re.match(r"(U|Q|L|F|D|J)\d", r) for r in absent) else "REVIEW", "board", "missing-footprint", f"{len(absent)} schematic part(s) are not on the board: {', '.join(absent[:10])}")
    if extras:
        add("VIOLATION" if any(re.match(r"(U|Q|L|F|D|J)\d", r) for r in extras) else "REVIEW", "board", "extra-footprint", f"{len(extras)} PCB footprint(s) are not in the netlist: {', '.join(extras[:10])}")
    if dnp_sch_only:
        add("REVIEW", "board", "dnp-mismatch", f"schematic marks DNP, PCB does not: {', '.join(sorted(dnp_sch_only)[:10])}")
    if dnp_pcb_only:
        add("VIOLATION", "board", "dnp-mismatch", f"PCB marks DNP, schematic treats as fitted: {', '.join(sorted(dnp_pcb_only)[:10])}")
    if getattr(board, "duplicate_refs", None):
        add("REVIEW", "board", "duplicate-footprint", f"duplicate footprint reference(s) on PCB, which netlist, assembly, and copper checks cannot tell apart: {', '.join(r or '(empty)' for r in board.duplicate_refs[:10])}")
    if getattr(board, "graphic_copper_count", 0) > 0:
        add("REVIEW", "board", "graphic-copper", f"{board.graphic_copper_count} graphic primitive(s) on copper layers are not modeled by copper or HV checks")


def _solve_pour(task: tuple[dict[float, Any], list[float], list[float]]) -> tuple[Any, float] | str:
    """2D current-flow solution on the finest grid that fits the cell budget: (result, grid_mm), or why there is none."""
    import copper_solver as cs
    nets, thick, loads = task
    last = "too large even for a 2.5 mm grid"
    finer = {0.3: 0.2, 0.5: 0.3, 0.8: 0.5, 1.2: 0.8, 1.8: 1.2, 2.5: 1.8}
    for start in finer:
        grid = start
        try:
            result = cs.solve(nets[grid], grid, thick, RHO_CU_OHM_MM, 0.018, 1.6, POUR_CELLS, loads)
            if result is None:  # a thermal spoke or neck narrower than the grid can vanish: look closer once
                grid = finer[start]
                result = cs.solve(nets[grid], grid, thick, RHO_CU_OHM_MM, 0.018, 1.6, 4 * POUR_CELLS, loads)
        except cs.TooManyCells as exc:
            last = str(exc)
            if grid != start:
                return f"no connection found on a {start:g} mm grid, and {last}"
            continue
        except (Uncheckable, ArithmeticError) as exc:
            return str(exc)
        return (result, grid) if result else f"no connection found on a {grid:g} mm grid"
    return last


def _solve_copper(board: Any, jobs: list[Any], oz: tuple[float, float]) -> dict[tuple[str, str], Any]:
    """Solve every path; several at once on separate cores, because one large plane takes seconds."""
    import copper_solver as cs
    out: dict[tuple[str, str], Any] = {}
    tasks: dict[tuple[str, str], Any] = {}
    for bname, net, src, wants, _ in jobs:
        try:
            build = lambda grid: cs.Net(board, net, src, [pads for pads, _ in wants], 3 * grid)
            tasks[bname, net] = ({grid: build(grid) for grid in (0.2, 0.3, 0.5, 0.8, 1.2, 1.8, 2.5)}, [oz[0 if ly in ("F.Cu", "B.Cu") else 1] * 0.0348 for ly in cs.physical_order(board.copper_layers)], [a / sum(a for _, a in wants) for _, a in wants])
        except Uncheckable as exc:
            out[bname, net] = str(exc)
    if len(tasks) > 2:
        try:
            with ProcessPoolExecutor(min(len(tasks), max(2, (os.cpu_count() or 2) // 2))) as pool:
                return {**out, **dict(zip(tasks, pool.map(_solve_pour, tasks.values())))}
        except (OSError, RuntimeError):  # no process pool here (sandbox, frozen app): one after the other
            pass
    return {**out, **{key: _solve_pour(task) for key, task in tasks.items()}}


def _run_pcb_back_annotation(g: BoardGraph, board_path: str, target_block: str | None, add) -> tuple[int, int, int]:
    """Back-annotate real PCB copper R, capacity, loop L*di/dt, and HV clearance onto g.nets, then re-verify power rails."""
    import copper_solver as cs
    from pcb_calc import ipc2221_current
    from pcb_audit import _load_checked

    board = _load_checked(board_path, all_zone_layers=True)
    if isinstance(board, str):
        add("UNCHECKABLE", "board", "pcb-load", board)
        return 0, 0, 0
    if min(g.copper_oz) <= 0:
        add("UNCHECKABLE", "board", "copper-oz", "copper_oz: [outer, inner] > 0 required for PCB copper checks")
        return 0, 0, 0

    rise = float(g.spec.get("trace_rise_c") or 10.0)
    stk = getattr(board, "stackup", None) or {}
    if stk:
        outer_mm = [v for k, v in stk.items() if k in ("F.Cu", "B.Cu")]
        inner_mm = [v for k, v in stk.items() if k.startswith("In")]
        diffs = []
        if outer_mm:
            pcb_out = (sum(outer_mm) / len(outer_mm)) / 0.0348
            if abs(pcb_out - g.copper_oz[0]) / max(pcb_out, 1e-6) > 0.10:
                diffs.append(f"outer spec {g.copper_oz[0]:g} oz vs PCB {sum(outer_mm) / len(outer_mm):.4f} mm ({pcb_out:.2f} oz)")
        if inner_mm:
            pcb_in = (sum(inner_mm) / len(inner_mm)) / 0.0348
            if abs(pcb_in - g.copper_oz[1]) / max(pcb_in, 1e-6) > 0.10:
                diffs.append(f"inner spec {g.copper_oz[1]:g} oz vs PCB {sum(inner_mm) / len(inner_mm):.4f} mm ({pcb_in:.2f} oz)")
        if diffs:
            add("REVIEW", "board", "pcb-stackup-mismatch", f"copper_oz differs from PCB stackup by >10%: {'; '.join(diffs)}")
    pours = {z.net for z in board.zones}
    selected = [b for b in g.blocks if target_block is None or b["name"] == target_block]

    _check_board_matches_netlist(g, board, add)
    jobs = _copper_jobs(g, selected, add)
    solved = _solve_copper(board, jobs, g.copper_oz)
    paths_checked = 0
    for bname, net, src, wants, surge in jobs:
        paths_checked += 1
        total_i = sum(a for _, a in wants)
        poured = net in pours
        if not poured:  # tracks and vias only: the cut with the least IPC-2221 capacity decides
            scale, tight = cs.copper_capacity(board, net, src, wants, g.copper_oz, rise)
            if scale <= 0:
                add("MISSING", bname, "pcb-unrouted", f"{short(net)}: no copper path connects {src[0]} to {wants[0][0][0]}")
                continue
            if scale < 2.0:
                add("VIOLATION" if scale < 1.0 else "REVIEW", bname, "pcb-copper-capacity" if scale < 1.0 else "pcb-copper-tight",
                    f"{short(net)}: carries {total_i:.2f} A, copper capacity {total_i * scale:.2f} A at {rise:g} C rise (bottleneck: {tight})")
        answer = solved[bname, net]
        if isinstance(answer, str):
            add("MISSING", bname, "pcb-copper-not-judged", f"{short(net)} could not be solved here; run copper_solver.py on it ({answer})")
            continue
        (r_ohm, top_via, peak_dens, far), grid = answer
        far_pad = wants[far][0][0]
        r_mohm = r_ohm * 1e3
        g.nets[net].parasitics["r_mohm_total"] = round(r_mohm, 3)
        g.nets[net].parasitics["copper_source"] = board_path
        drop_mv = total_i * r_mohm  # at the consumer that loses most, every consumer drawing its own share
        why = []
        vr = g.nets[net].v_range
        v_ref = min(abs(x) for x in vr) if vr and vr[0] * vr[1] > 0 else None
        if v_ref and drop_mv > 30.0 * v_ref:
            why.append(f"{far_pad} loses {drop_mv:.0f} mV, more than 3% of {v_ref:g} V")
        elif v_ref and drop_mv * surge > 30.0 * v_ref:
            why.append(f"{far_pad} loses {drop_mv * surge:.0f} mV at the {total_i * surge:.2f} A peak, more than 3% of {v_ref:g} V")
        if poured:
            if grid > 0.8:  # a neck narrower than one cell is drawn one cell wide: good enough for the drop, not for the neck
                add("REVIEW", bname, "pcb-pour-coarse", f"{short(net)} is too large for a fine grid here ({grid:g} mm used); find its narrowest place with copper_solver.py")
            dens_a, layer = total_i * peak_dens[0], cs.physical_order(board.copper_layers)[peak_dens[3]]
            slow = 4.4 if layer in ("F.Cu", "B.Cu") else 2.2  # IPC-2221, 1 mm wide, 40 C rise: a long neck must stay below, a short one cools into the pour
            where = f"{dens_a:.1f} A per mm width per oz at ({peak_dens[1]:.1f}, {peak_dens[2]:.1f}) {layer}"
            if dens_a > (melt := 15.0 if slow > 4 else 7.5):  # inner layers carry half at the same rise
                why.append(f"{where}, limit {melt:g}")
            elif dens_a > slow:
                add("REVIEW", bname, "pcb-neck", f"{short(net)}: {where}; above {slow:g} only a short neck stays cool")
        share_note = ""
        if top_via[0] > 0:
            g.nets[net].parasitics["max_via_share_pct"] = round(100 * top_via[0], 1)
            share_note = f", max via share {100 * top_via[0]:.0f}%"
            drill = min((v.drill for v in board.vias if v.net == net and math.dist((v.x, v.y), top_via[1:3]) < 0.01), default=0.5)
            hot = (total_i * top_via[0] / ipc2221_current(math.pi * (drill + 0.018) * 0.018 / 0.00064516, 1.0, 0.024)) ** (1 / 0.44)  # rise in C
            note = f"via at ({top_via[1]:.1f}, {top_via[2]:.1f}), {drill:.2f} mm drill, carries {total_i * top_via[0]:.1f} A: about {hot:.0f} C rise by IPC-2221"
            own = _via_rise(board, net, *top_via[1:3], drill, total_i * top_via[0], total_i * total_i * r_ohm, g.copper_oz) if hot > 40.0 else None
            if own is not None and own <= 40.0:  # the same 40 C that tracks may rise
                add("REVIEW", bname, "pcb-via-between-pours", f"{short(net)}: {note}, which treats the barrel as a long wire. With the pours that cool it and the vias beside it, the heat of the vias alone makes about {own:.0f} C; add vias if there is room")
            elif hot > 40.0:
                why.append(note + (f", about {own:.0f} C when the pours at both ends and the vias beside it are counted (limit 40 C)" if own is not None else ""))
            elif hot > 20.0:
                add("REVIEW", bname, "pcb-via-warm", f"{short(net)}: {note}")
        if why:
            add("VIOLATION", bname, "pcb-copper-overload", f"{short(net)} at {total_i:.2f} A: {'; '.join(why)}")
        add("INFO", bname, "pcb-pour-backannotate" if poured else "pcb-copper-backannotate",
            f"{short(net)} ({grid:g} mm grid): R_cu={r_mohm:.2f} mOhm -> {drop_mv:.1f} mV, {total_i * total_i * r_ohm * 1e3:.1f} mW at {total_i:.2f} A{share_note}")

    # Re-run whole-board power network WITH back-annotated copper resistances to catch cumulative rail-drift
    if target_block is None and any(nn.parasitics.get("r_mohm_total") for nn in g.nets.values()):
        try:
            sol_cu = solve_power_network(g, include_copper_parasitics=True)
            for corner, label in ((0, "min Vin"), (1, "max Vin")):
                c = sol_cu["corners"][corner]
                for net, blk in sol_cu["makers"].items():
                    lo, hi = _block_v_range(g, net)
                    v = c["volts"][net]
                    if not lo - 0.02 <= v <= hi + 0.02:
                        add("VIOLATION", blk["name"], "pcb-rail-drift-after-copper",
                            f"[{label}] with real PCB copper R, {short(net)} drops to {v:.2f} V (outside [{lo:g}, {hi:g}] V)")
        except Uncheckable as exc:
            add("UNCHECKABLE", "board", "pcb-resolve", str(exc))

    # Critical switching loop inductance & L * di/dt voltage overshoot check
    loops_checked = 0
    for b in selected:
        for lp in b.get("critical_loops") or []:
            if not isinstance(lp, dict) or not lp.get("pins"):
                continue
            loops_checked += 1
            est = _estimate_loop_inductance_nh(board, [str(x) for x in lp["pins"]])
            if est is None:
                add("UNCHECKABLE", b["name"], "loop-pins", f"critical loop '{lp.get('name', '?')}': pad(s) not found on PCB")
                continue
            l_nh, perim_mm = est
            if lp.get("max_l_nh") is None and lp.get("di_dt_a_ns") is None:
                add("MISSING", b["name"], "loop-limits", f"critical loop '{lp.get('name', '?')}' (~{l_nh:.1f} nH) has neither max_l_nh nor di_dt_a_ns, so nothing was judged")
            if lp.get("max_l_nh") is not None and l_nh > float(lp["max_l_nh"]):
                add("VIOLATION", b["name"], "loop-inductance",
                    f"loop '{lp.get('name', '?')}': perimeter {perim_mm:.1f} mm -> ~{l_nh:.1f} nH > max {float(lp['max_l_nh']):g} nH")
            if perim_mm > 30.0:
                add("REVIEW", b["name"], "loop-long", f"critical loop '{lp.get('name', '?')}' is {perim_mm:.0f} mm around: move its capacitor to the pins, it radiates with its area whatever the voltage rating allows")
            if lp.get("di_dt_a_ns") is not None and b.get("in"):
                v_spike = l_nh * float(lp["di_dt_a_ns"])  # nH * A/ns = V!
                v_in_hi = _block_v_range(g, str(b["out"] if b["type"] == "boost" and b.get("out") else b["in"]))[1]  # a boost switch blocks V_out
                if b["type"] == "buck_boost" and b.get("out"):
                    v_in_hi = max(v_in_hi, _block_v_range(g, str(b["out"]))[1])
                v_peak = v_in_hi + v_spike
                # Compare against primary switch/IC voltage rating
                prim = b.get("ic") or b.get("part") or b.get("high") or (b.get("high_fets") or [None])[0]
                v_lim = None
                if leg := buck_boost_legs(g, b) if b["type"] == "buck_boost" else None:  # each transistor against the rail of its own leg
                    here = {str(x).split(".")[0] for x in lp["pins"]}
                    rated = [(_block_v_range(g, str(b[side]))[1], r) for side in ("in", "out") for r in leg[f"{side}_hi"] + leg[f"{side}_lo"]]
                    if rated := [x for x in rated if x[1] in here] or rated:
                        v_in_hi, prim = max(rated, key=lambda x: (x[0] + v_spike) / float(g.nodes[x[1]].limits.get("vds_max") or 1e-9))
                        v_peak = v_in_hi + v_spike
                if prim and prim in g.nodes:
                    lim = g.nodes[prim].limits
                    v_lim = lim.get("vds_max") or lim.get("vsw_max") or (lim.get("vin_max") if b["type"] != "boost" else None) or lim.get("v_abs_max")
                if v_lim is not None and v_peak > float(v_lim):
                    add("VIOLATION", b["name"], "pcb-ringing-overvoltage",
                        f"loop '{lp.get('name', '?')}': {'V_out' if b['type'] == 'boost' else 'V_in'}({v_in_hi:g} V) + L*di/dt({l_nh:.1f} nH * {lp['di_dt_a_ns']:g} A/ns = {v_spike:.1f} V) = {v_peak:.1f} V > {prim} limit {float(v_lim):g} V")
                elif v_lim is None:
                    add("MISSING", b["name"], "loop-limits", f"loop '{lp.get('name', '?')}': no vds_max, vin_max, or v_abs_max to compare {v_peak:.1f} V with")
                else:
                    add("INFO", b["name"], "loop-ringing-ok",
                        f"loop '{lp.get('name', '?')}': ~{l_nh:.1f} nH ({perim_mm:.1f} mm) -> V_peak={v_peak:.1f} V <= {float(v_lim):g} V")

    for b in selected:
        if b["type"] not in ("buck", "boost") or b.get("critical_loops") or b.get("ic") not in g.nodes:
            continue
        if (loop := _converter_loop(g, board, b)) is None:
            add("REVIEW", b["name"], "input-loop", f"no ceramic found between the switch and ground of {b['ic']}: its hot loop was not judged")
            continue
        loops_checked += 1
        l_nh, mm, cap = loop
        lim = g.nodes[b["ic"]].limits
        t_sw = float(lim.get("t_edge_ns") or 5.0)
        if lim.get("t_edge_ns") is None:
            g.assume(f"{b['ic']}:edge", f"the switch current of {b['ic']} changes over in 5 ns (limits.t_edge_ns)")
        amps = 1.3 * max((getattr(g, "solution", {}) or {}).get("amps_peak", {}).get(g.resolve_net(str(b["out"])), 0.0), float(b.get("current_a") or 0.0), float(b.get("peak_a") or 0.0))
        volts = _block_v_range(g, str(b["in" if b["type"] == "buck" else "out"]))[1]
        if b["type"] == "boost":
            amps *= volts / max(0.85 * _block_v_range(g, str(b["in"]))[0], 1e-3)
        top, hard = volts + l_nh * amps / t_sw, lim.get("vsw_max") or lim.get("v_abs_max")
        v_lim = hard or lim.get("vin_max")
        text = f"hot loop {b['ic']} - {cap}: {mm:.0f} mm, ~{l_nh:.0f} nH; {volts:g} V + {l_nh * amps / t_sw:.1f} V spike ({amps:.2g} A in {t_sw:g} ns) = {top:.1f} V"
        sure = volts + l_nh * amps / (t_sw if lim.get("t_edge_ns") is not None else 2.0 * t_sw)  # an assumed edge must not decide alone
        if v_lim and top > float(v_lim):
            add("VIOLATION" if hard and sure > float(v_lim) else "REVIEW", b["name"], "input-loop", f"{text}, above {float(v_lim):g} V")
        elif l_nh > 15.0 or (v_lim and top > 0.8 * float(v_lim) and l_nh * amps / t_sw > 0.05 * float(v_lim)):
            add("REVIEW", b["name"], "input-loop", text + (f", close to {float(v_lim):g} V" if v_lim and top > 0.8 * float(v_lim) else "; move the capacitor closer"))
        else:
            add("INFO", b["name"], "input-loop", text)

    bare = [b["name"] for b in selected if b["type"] in ("half_bridge", "three_phase_bridge", "buck_boost") and not b.get("critical_loops")]
    if bare:
        add("REVIEW", "board" if target_block is None else target_block, "loop-not-declared", f"no critical_loops for {', '.join(bare[:6])}: switching-loop inductance was not judged")

    hv_checked = _check_hv_clearance(g, board, add) if target_block is None else 0
    return paths_checked, loops_checked, hv_checked


def _run_single_fault_fmea(g: BoardGraph, target_block: str | None, add) -> int:
    """Inject single open/short faults into feedback and MNA voltage dividers and check if downstream parts survive."""
    sol = getattr(g, "solution", {}) or {}
    selected = [b for b in g.blocks if target_block is None or b["name"] == target_block]
    explicit_targets = set(g.spec.get("fmea_targets") or [])
    single_fault = bool(g.spec.get("single_fault_required"))  # the project demands that one failed part destroys nothing else
    faults_tested = 0

    # 1. Feedback divider open/short FMEA on buck/boost regulators:
    #    If lower FB resistor opens -> V_out drops to V_ref (fail-safe).
    #    If upper FB resistor opens or lower FB shorts -> V_FB=0 -> V_out runs away up to V_in,max (buck)!
    for b in selected:
        if b["type"] not in ("buck", "linear", "boost", "buck_boost") or not b.get("ic") or b["ic"] not in g.nodes or not b.get("out"):
            continue
        ic = b["ic"]
        out_net = g.resolve_net(str(b["out"]))
        fb = g.nodes[ic].pin_net(r"V?(FB|ADJ|SENSE)\d?")
        if not fb or fb == out_net:
            continue
        top_r = [t.ref for t in g.nets[fb].terminals if g.nodes[t.ref].is_a("R") and set(behind_shunt(g, out_net)) & set(g.nodes[t.ref].other_nets(fb))]
        low_r = [t.ref for t in g.nets[fb].terminals if g.nodes[t.ref].is_a("R") and any(g.is_gnd_net(x) for x in g.nodes[t.ref].other_nets(fb))]
        if top_r and low_r:
            faults_tested += 1
            if b["type"] in ("boost", "buck_boost"):
                lim = g.nodes[ic].limits.get("v_ovp_max")
                if lim is None:
                    add("MISSING" if single_fault or {*top_r, *low_r} & explicit_targets else "REVIEW", b["name"], "fmea-boost-runaway",
                        f"single fault ({'/'.join(top_r)} open or {'/'.join(low_r)} short) drives {short(out_net)} up without a limit from the input; give v_ovp_max of {ic} if it has output over-voltage protection")
                    continue
                v_in_hi = float(lim)
            else:
                v_in_hi = _block_v_range(g, str(b["in"]))[1]
            # Check if any clamp protects out_net below downstream v_abs_max
            clamps = [blk for blk in g.blocks if blk["type"] == "clamp" and blk.get("in") and g.resolve_net(str(blk["in"])) == out_net]
            v_fault = v_in_hi
            if clamps:
                # The converter keeps pushing its current limit into the clamp: a pulse rating does not survive that
                ilim = float(g.nodes[ic].limits.get("ilim_max") or g.nodes[ic].limits.get("ilim_min") or 0.0)
                for c in clamps:
                    lim = g.nodes[c["part"]].limits if c.get("part") in g.nodes else {}
                    if lim.get("vc_max") is None or float(lim["vc_max"]) >= v_in_hi:
                        continue
                    need_w = float(lim["vc_max"]) * ilim
                    if ilim > 0 and float(lim.get("p_max_w") or 0.0) >= need_w:
                        v_fault = min(v_fault, float(lim["vc_max"]))
                    else:
                        add("INFO", b["name"], "fmea-clamp-not-credited", f"{c['part']} would have to absorb about {need_w:.0f} W for as long as the fault lasts; give a continuous p_max_w above that, or add a crowbar and fuse")
            # Check downstream capacitors & parts with v_abs_max on out_net
            victims: list[str] = []
            blind = [t.ref for t in g.nets[out_net].terminals if t.ref != ic and g.nodes[t.ref].is_a("U") and t.kicad_type.startswith("power_in") and g.nodes[t.ref].limits.get("v_abs_max") is None]
            if blind:
                add("MISSING" if single_fault or {*top_r, *low_r} & explicit_targets else "REVIEW", b["name"], "fmea-victim-unknown",
                    f"a feedback fault drives {short(out_net)} toward {v_fault:g} V; give limits.v_abs_max of {', '.join(sorted(set(blind))[:6])} to judge it")
            for t in g.nets[out_net].terminals:
                cn = g.nodes[t.ref]
                if t.ref == ic:
                    continue
                v_abs = cn.limits.get("v_abs_max")
                if v_abs is not None and v_fault > float(v_abs):
                    victims.append(f"{t.ref} (abs_max {float(v_abs):g}V)")
                elif cn.is_a("C"):
                    rated = cn.rated_v()
                    if rated is not None and v_fault > rated:
                        victims.append(f"{t.ref} ({rated:g}V cap)")
            if victims:
                lv = "VIOLATION" if single_fault or {*top_r, *low_r} & explicit_targets else "REVIEW"
                add(lv, b["name"], "fmea-fb-open-overvoltage",
                    f"single fault ({'/'.join(top_r)} open or {'/'.join(low_r)} short) drives {short(out_net)} toward {v_fault:g} V -> exceeds {', '.join(victims[:4])}")

    # 2. MNA passive divider lower-leg open FMEA (e.g. battery voltage sense divider losing GND leg -> MCU ADC clamp current!)
    if sol.get("corners"):
        c1 = sol["corners"][1]
        fixed_v = c1["volts"]
        base_mna_v = c1["mna_volts"]
        # Find ground-tied resistors connected to an MNA-solved intermediate net with a clamped IC pin
        cand_low_res: list[tuple[str, str]] = []
        for ref, cn in sorted(g.nodes.items()):
            if not cn.is_a("R") or not cn.ends:
                continue
            ends = cn.ends
            if any(g.is_gnd_net(x) for x in ends):
                other = [x for x in ends if not g.is_gnd_net(x)]
                if len(other) == 1 and other[0] in base_mna_v and other[0] not in fixed_v:
                    cand_low_res.append((ref, other[0]))

        for r_low, mid_net in cand_low_res:
            # Inject open-circuit fault on r_low and re-solve MNA
            fault_v, _, _ = solve_linear_mna(g, fixed_v, resistor_override={r_low: math.inf})
            if mid_net not in fault_v:
                continue
            faults_tested += 1
            # Every clamped pin whose net moves with this fault, also one behind a series resistor
            for net in sorted(n for n, v in fault_v.items() if n not in fixed_v and abs(v - base_mna_v.get(n, v)) > 1e-6):
                v_fault_net = fault_v[net]
                for t in g.nets[net].terminals:
                    ps = _pin_spec_for(g.nodes[t.ref], t)
                    if not ps:
                        continue
                    v_clamp = None
                    if ps.get("domain"):
                        try:
                            dnet = g.resolve_net(str(ps["domain"]))
                            if ps.get("five_v_tolerant"):
                                v_clamp = float(ps.get("v_abs_max") or 5.5)
                            elif g.nets[dnet].v_range:
                                v_clamp = g.nets[dnet].v_range[0] + float(ps.get("domain_plus_v", 0.3))
                        except Uncheckable:
                            pass
                    if ps.get("v_abs_max") is not None:
                        v_clamp = min(v_clamp, float(ps["v_abs_max"])) if v_clamp is not None else float(ps["v_abs_max"])
                    if v_clamp is None or v_fault_net <= v_clamp + 1e-6:
                        continue
                    # Source resistance seen by the pin: push 1 mA into the net and read how far it moves
                    probe, _, _ = solve_linear_mna(g, fixed_v, resistor_override={r_low: math.inf}, inject_a={net: 1e-3})
                    r_th = max((probe[net] - v_fault_net) / 1e-3, 1.0)
                    clamp_max_ma = float(ps.get("clamp_max_ma", 2.0))
                    i_ma = 1e3 * (v_fault_net - v_clamp) / r_th
                    if i_ma > clamp_max_ma:
                        add("VIOLATION", target_block or "board", "fmea-divider-open-clamp",
                            f"single fault ({r_low} open): {short(net)} rises to {v_fault_net:.1f} V -> {t.ref}.{t.pin} ESD clamp sees {i_ma:.2f} mA (via R_th={r_th:.0f} ohm) > {clamp_max_ma:g} mA limit")
                    else:
                        add("INFO", target_block or "board", "fmea-divider-open-safe",
                            f"single fault ({r_low} open): {short(net)} rises to {v_fault_net:.1f} V, limited by R_th={r_th:.0f} ohm to {i_ma:.2f} mA <= {clamp_max_ma:g} mA")

    return faults_tested


def check_c7_pcb_and_fmea(
    g: BoardGraph,
    board_path: str | None = None,
    target_block: str | None = None,
) -> CheckSummary:
    from board_graph import Finding, _summarize

    findings: list[Finding] = []
    add = lambda lv, sc, rule, txt: findings.append(Finding("c7_pcb_and_fmea", lv, sc, rule, txt))

    paths_checked = loops_checked = hv_checked = 0
    if board_path:
        paths_checked, loops_checked, hv_checked = _run_pcb_back_annotation(g, board_path, target_block, add)
    else:
        add("REVIEW", target_block or "board", "pcb-not-supplied", "no --board .kicad_pcb given: PCB copper back-annotation and loop L*di/dt skipped (schematic-stage FMEA still runs)")

    faults_tested = _run_single_fault_fmea(g, target_block, add)

    if board_path and not paths_checked and not loops_checked:
        add("MISSING", target_block or "board", "nothing-checked", "a board was given but no power path or switching loop could be measured on it")
    cov = f"pcb_paths={paths_checked}, critical_loops={loops_checked}, hv_nets={hv_checked} (tracks, vias, pads; not pours), single_faults={faults_tested}"
    return _summarize("c7_pcb_and_fmea", "C7 PCB Parasitic Back-Annotation & Single-Fault FMEA", findings, cov)
