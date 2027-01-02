#!/usr/bin/env python3
"""Check C7: PCB Parasitic Back-Annotation (resistance, via sharing, loop L*di/dt) & Single-Fault FMEA for board_graph.py.

Stdlib only; integrates copper_solver.py, block_check.copper_capacity, and pcb_audit.py directly onto the canonical BoardGraph.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from bg_checks import _block_v_range, _pin_spec_for, solve_linear_mna, solve_power_network
from netlist_rules import Uncheckable, is_ground, ohms, short

if TYPE_CHECKING:
    from board_graph import BoardGraph, CheckSummary


# Copper resistivity at 25 C (Ohm * mm^2 / mm) adjusted conservatively to ~55 C operating copper (~1.12x)
RHO_CU_OHM_MM = 1.724e-5 * 1.12


def _segment_path_resistance_ohm(board: Any, net: str, src_pads: list[str], dst_pads: list[str], oz: tuple[float, float]) -> float | None:
    """Shortest-path (Dijkstra) copper resistance estimate between src_pads and dst_pads on a non-pour net."""
    from pcb_audit import _pt_rot_rect_dist, _pt_seg_dist, _via_layer_set

    pads = [p for fp in board.footprints.values() for p in fp.pads if p.net == net]
    segs = [s for s in board.segments if s.net == net]
    vias = [v for v in board.vias if v.net == net]
    if not pads or not segs:
        return None

    # Build resistance graph: nodes = pads (0..np-1), seg endpoints (np..), vias
    np_n = len(pads)
    pts: list[tuple[str, float, float]] = []
    adj: dict[int, list[tuple[int, float]]] = defaultdict(list)

    def link(u: int, v: int, r: float) -> None:
        adj[u].append((v, r))
        adj[v].append((u, r))

    # Each segment has two endpoint nodes connected by segment R = rho * L / (w * t)
    seg_nodes: list[tuple[int, int]] = []
    for s in segs:
        a_id = np_n + len(pts)
        pts.append((s.layer, s.x1, s.y1))
        b_id = np_n + len(pts)
        pts.append((s.layer, s.x2, s.y2))
        seg_nodes.append((a_id, b_id))
        inner = s.layer not in ("F.Cu", "B.Cu")
        thick_mm = max(oz[1 if inner else 0] * 0.0348, 1e-4)
        length_mm = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
        r_seg = RHO_CU_OHM_MM * length_mm / max(s.width * thick_mm, 1e-6)
        link(a_id, b_id, r_seg)

    # Connect touching segment endpoints on the same layer
    for i in range(len(pts)):
        li, xi, yi = pts[i]
        for j in range(i):
            lj, xj, yj = pts[j]
            if li == lj and math.hypot(xi - xj, yi - yj) <= 0.15:
                link(np_n + i, np_n + j, 0.0)

    # Connect pads to nearby segment endpoints / segment bodies
    for pi, p in enumerate(pads):
        for si, s in enumerate(segs):
            if s.layer not in p.layers:
                continue
            a_id, b_id = seg_nodes[si]
            if _pt_seg_dist(p.wx, p.wy, s.x1, s.y1, s.x2, s.y2)[0] <= max(p.sx, p.sy, s.width) / 2.0 + 0.05:
                # Attach to closer endpoint (conservative upper bound)
                da = math.hypot(p.wx - s.x1, p.wy - s.y1)
                db = math.hypot(p.wx - s.x2, p.wy - s.y2)
                link(pi, a_id if da <= db else b_id, 0.0)

    # Connect vias to touching pads & segment endpoints (barrel resistance ~ rho * 1.6mm / (pi * d * 0.018mm))
    via_base = np_n + len(pts)
    for vi, v in enumerate(vias):
        vid = via_base + vi
        vlayers = set(_via_layer_set(v, board.copper_layers))
        r_via = RHO_CU_OHM_MM * 1.6 / max(math.pi * (v.drill + 0.018) * 0.018, 1e-6)
        for pi, p in enumerate(pads):
            if (p.layers & vlayers) and _pt_rot_rect_dist(v.x, v.y, p) <= v.size / 2.0 + 0.05:
                link(vid, pi, r_via / 2.0)
        for idx_pt, (lp, xp, yp) in enumerate(pts):
            if lp in vlayers and math.hypot(v.x - xp, v.y - yp) <= v.size / 2.0 + 0.15:
                link(vid, np_n + idx_pt, r_via / 2.0)

    # Dijkstra from src_pads to dst_pads
    pad_idx: dict[str, list[int]] = defaultdict(list)
    for pi, p in enumerate(pads):
        pad_idx[f"{p.ref}.{p.num}"].append(pi)
    starts = [pi for nm in src_pads for pi in pad_idx[nm]]
    goals = {pi for nm in dst_pads for pi in pad_idx[nm]}
    if not starts or not goals:
        return None

    import heapq
    dist: dict[int, float] = {s: 0.0 for s in starts}
    pq: list[tuple[float, int]] = [(0.0, s) for s in starts]
    while pq:
        d_cur, u = heapq.heappop(pq)
        if u in goals:
            return d_cur
        if d_cur > dist.get(u, math.inf) + 1e-12:
            continue
        for w, cost in adj[u]:
            nd = d_cur + cost
            if nd < dist.get(w, math.inf):
                dist[w] = nd
                heapq.heappush(pq, (nd, w))
    return None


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
    # Closed polygon perimeter (mm)
    perim = sum(math.hypot(coords[(i + 1) % len(coords)][0] - coords[i][0],
                           coords[(i + 1) % len(coords)][1] - coords[i][1])
                for i in range(len(coords)))
    # Conservative planar loop inductance: ~0.5 nH/mm on 4+ layer board with adjacent plane, ~0.8 nH/mm on 2-layer
    nh_per_mm = 0.5 if len(board.copper_layers) >= 4 else 0.8
    return perim * nh_per_mm, perim


def _min_hv_clearance_mm(v_peak: float) -> tuple[float, float]:
    """Return (violation_mm, review_mm) clearance thresholds (IPC-2221B coated B4 floor / IEC 60664 uncoated)."""
    if v_peak >= 300.0:
        return 2.0, 2.5
    if v_peak >= 150.0:
        return 1.25, 1.6
    if v_peak >= 60.0:
        return 0.40, 0.60
    return 0.15, 0.25  # 30..60 V: 0.15 mm coated floor, 0.25 mm review margin


def _check_hv_clearance(g: BoardGraph, board: Any, add) -> int:
    """Spatial-hashed PCB edge-to-edge clearance audit for high-voltage nets (V_max >= 30 V) on same copper layers."""
    from pcb_audit import _pt_rot_rect_dist, _pt_seg_dist

    sol = getattr(g, "solution", {}) or {}
    corners = sol.get("corners", {})

    def max_simultaneous_dv(net_a: str, net_b: str, v_hi_a: float) -> float:
        """Largest simultaneous voltage difference |V(a) - V(b)| across solved corners (handles tied series rails)."""
        if corners:
            dvs = []
            for c in corners.values():
                va = c["mna_volts"].get(net_a)
                vb = c["mna_volts"].get(net_b)
                if va is not None and vb is not None:
                    dvs.append(abs(va - vb))
            if dvs:
                return max(dvs)
        other_nn = g.nets.get(net_b)
        if other_nn and other_nn.is_gnd:
            return v_hi_a
        if other_nn and other_nn.v_range is not None:
            va_rng = g.nets[net_a].v_range or (0.0, v_hi_a)
            return max(abs(va_rng[1] - other_nn.v_range[0]), abs(other_nn.v_range[1] - va_rng[0]))
        return v_hi_a  # unknown foreign net: conservatively assume it can be at GND

    hv_nets: dict[str, tuple[float, float | None]] = {}  # full_net -> (v_hi, custom_clear_mm)
    for nname, nn in g.nets.items():
        if nn.is_gnd or nn.v_range is None:
            continue
        v_hi = max(abs(nn.v_range[0]), abs(nn.v_range[1]))
        raw_cfg = (g.spec.get("nets") or {}).get(nn.short_name) or (g.spec.get("nets") or {}).get(nname)
        custom = float(raw_cfg["clearance_min_mm"]) if isinstance(raw_cfg, dict) and raw_cfg.get("clearance_min_mm") is not None else None
        if v_hi >= 30.0 or custom is not None:
            hv_nets[nname] = (v_hi, custom)
    if not hv_nets:
        return 0

    cell = 5.0  # 5 mm spatial hash grid keeps 13 MB boards fast
    pad_grid: dict[tuple[str, int, int], list[Any]] = defaultdict(list)
    for fp in board.footprints.values():
        for p in fp.pads:
            gx, gy = int(math.floor(p.wx / cell)), int(math.floor(p.wy / cell))
            for lyr in p.layers:
                if lyr in board.copper_layers:
                    pad_grid[lyr, gx, gy].append(p)

    # Check HV segments against foreign-net pads on the same layer using true rotated-rectangle distance
    worst_by_pair: dict[tuple[str, str], tuple[float, float, float, float, str]] = {}
    for s in board.segments:
        if s.net not in hv_nets:
            continue
        v_hi, custom = hv_nets[s.net]
        req_bound = custom if custom is not None else _min_hv_clearance_mm(v_hi)[1]
        xlo, xhi = min(s.x1, s.x2) - req_bound - 2.0, max(s.x1, s.x2) + req_bound + 2.0
        ylo, yhi = min(s.y1, s.y2) - req_bound - 2.0, max(s.y1, s.y2) + req_bound + 2.0
        for gx in range(int(math.floor(xlo / cell)), int(math.floor(xhi / cell)) + 1):
            for gy in range(int(math.floor(ylo / cell)), int(math.floor(yhi / cell)) + 1):
                for p in pad_grid.get((s.layer, gx, gy), ()):
                    if not p.net or p.net == s.net:
                        continue
                    dv = max_simultaneous_dv(s.net, p.net, v_hi)
                    if dv < 30.0 and custom is None:
                        continue
                    viol_mm, rev_mm = (custom, custom) if custom is not None else _min_hv_clearance_mm(dv)
                    d_center, t_par = _pt_seg_dist(p.wx, p.wy, s.x1, s.y1, s.x2, s.y2)
                    if d_center - s.width / 2.0 - math.hypot(p.sx, p.sy) / 2.0 > rev_mm:
                        continue
                    cx, cy = s.x1 + t_par * (s.x2 - s.x1), s.y1 + t_par * (s.y2 - s.y1)
                    edge_gap = _pt_rot_rect_dist(cx, cy, p) - s.width / 2.0
                    if edge_gap < rev_mm:
                        pair_k = (s.net, p.net)
                        prev = worst_by_pair.get(pair_k)
                        if prev is None or edge_gap < prev[0]:
                            worst_by_pair[pair_k] = (edge_gap, viol_mm, rev_mm, dv, f"{s.layer} near {p.ref}.{p.num} ({p.wx:.1f},{p.wy:.1f})")

    for (hv_n, other_n), (gap, viol_mm, rev_mm, dv, where) in sorted(worst_by_pair.items()):
        if gap < 0.0:
            continue  # KiCad DRC handles literal short overlaps
        lv = "VIOLATION" if gap < viol_mm else "REVIEW"
        lim = viol_mm if gap < viol_mm else rev_mm
        add(lv, "board", "hv-clearance",
            f"{short(hv_n)} to {short(other_n)} (dV={dv:g} V): {gap:.3f} mm < {lim:g} mm clearance ({where})")
    return len(hv_nets)


def _run_pcb_back_annotation(g: BoardGraph, board_path: str, target_block: str | None, add) -> tuple[int, int, int]:
    """Back-annotate real PCB copper R, capacity, loop L*di/dt, and HV clearance onto g.nets, then re-verify power rails."""
    from block_check import copper_capacity
    from pcb_audit import _load_checked

    board = _load_checked(board_path, all_zone_layers=True)
    if isinstance(board, str):
        add("UNCHECKABLE", "board", "pcb-load", board)
        return 0, 0, 0
    if min(g.copper_oz) <= 0:
        add("UNCHECKABLE", "board", "copper-oz", "copper_oz: [outer, inner] > 0 required for PCB copper checks")
        return 0, 0, 0

    rise = float(g.spec.get("trace_rise_c") or 10.0)
    sol = getattr(g, "solution", {}) or {}
    amps_cont = sol.get("amps_cont", {})
    pours = {z.net for z in board.zones}
    selected = [b for b in g.blocks if target_block is None or b["name"] == target_block]

    # Collect power paths to audit: (block_name, net, src_pads, [(dst_pads, amps)])
    jobs: list[tuple[str, str, list[str], list[tuple[list[str], float]]]] = []
    for b in selected:
        bt, name = b["type"], b["name"]
        if bt == "buck" and (hit := g.coil_of(b)):
            coil_ref, sw_net, out_net = hit
            i_out = amps_cont.get(out_net, 0.0) or float(b.get("current_a") or 0.0)
            if i_out > 0:
                src = g.nodes[b["ic"]].pins_on(sw_net)
                dst = g.nodes[coil_ref].pins_on(sw_net)
                if src and dst:
                    jobs.append((name, sw_net, src, [(dst, i_out)]))
        if bt in ("series", "filter", "switch") and b.get("in") and b.get("out"):
            in_net, out_net = g.resolve_net(str(b["in"])), g.resolve_net(str(b["out"]))
            i_out = amps_cont.get(out_net, 0.0) or float(b.get("current_a") or 0.0)
            ref = b.get("part") or b.get("l")
            if ref and i_out > 0:
                # Find upstream supplier pad on in_net (if from supply connector)
                for sname, sdata in g.supplies.items():
                    if g.resolve_net(sname) == in_net and sdata.get("connector") in g.nodes:
                        src = g.nodes[sdata["connector"]].pins_on(in_net)
                        dst = g.nodes[ref].pins_on(in_net)
                        if src and dst:
                            jobs.append((name, in_net, src, [(dst, i_out)]))

    paths_checked = 0
    for bname, net, src, wants in jobs:
        paths_checked += 1
        total_i = sum(a for _, a in wants)
        if net in pours:
            # Delegate to 2D KCL pour solver (copper_solver.py) for real resistance & hotspot current sharing
            try:
                import copper_solver as cs
                dst_all = [p for plist, _ in wants for p in plist]
                net_obj = cs.Net(board, net, src, dst_all, 0.15)
                layers_ord = cs.physical_order(board.copper_layers)
                thick = [g.copper_oz[0 if ly in ("F.Cu", "B.Cu") else 1] * 0.0348 for ly in layers_ord]
                solved_pour = None
                for h_mm in (0.3, 0.5, 0.8, 1.2, 1.8, 2.5):
                    solved_pour = cs.solve(net_obj, h_mm, thick, RHO_CU_OHM_MM, 0.018, 1.6, 300000)
                    if solved_pour is not None:
                        break
                if solved_pour is None:
                    raise Uncheckable("pour exceeds 2D grid budget even at 2.5 mm step")
                r_ohm, top_via, peak_dens = solved_pour
                r_mohm = r_ohm * 1e3
                g.nets[net].parasitics["r_mohm_total"] = round(r_mohm, 3)
                g.nets[net].parasitics["copper_source"] = board_path
                drop_mv = total_i * r_mohm
                share_note = ""
                if top_via and top_via[0] > 0:
                    g.nets[net].parasitics["max_via_share_pct"] = round(100 * top_via[0], 1)
                    share_note = f", max via share {100 * top_via[0]:.0f}%"
                add("INFO", bname, "pcb-pour-backannotate",
                    f"{short(net)} (2D KCL pour): R_cu={r_mohm:.2f} mOhm -> {drop_mv:.1f} mV, {total_i * total_i * r_ohm * 1e3:.1f} mW at {total_i:.2f} A{share_note}")
            except Exception as exc:
                add("REVIEW", bname, "pcb-pour-note", f"{short(net)} uses a copper pour; run copper_solver.py ({exc})")
            continue

        # Track/via path: check IPC-2221 max-flow capacity AND back-annotate actual copper resistance
        scale, tight = copper_capacity(board, net, src, wants, g.copper_oz, rise)
        if scale <= 0:
            add("MISSING", bname, "pcb-unrouted", f"{short(net)}: no copper path connects {src[0]} to {wants[0][0][0]}")
        elif scale < 1.0:
            add("VIOLATION", bname, "pcb-copper-capacity",
                f"{short(net)}: carries {total_i:.2f} A, copper capacity {total_i * scale:.2f} A at {rise:g} C rise (bottleneck: {tight})")
        elif scale < 2.0:
            add("REVIEW", bname, "pcb-copper-tight",
                f"{short(net)}: carries {total_i:.2f} A, capacity {total_i * scale:.2f} A (bottleneck: {tight})")

        dst_all = [p for plist, _ in wants for p in plist]
        r_ohm = _segment_path_resistance_ohm(board, net, src, dst_all, g.copper_oz)
        if r_ohm is not None:
            r_mohm = r_ohm * 1e3
            g.nets[net].parasitics["r_mohm_total"] = round(r_mohm, 3)
            g.nets[net].parasitics["copper_source"] = board_path
            drop_mv = total_i * r_mohm
            v_lo = g.nets[net].v_range[0] if g.nets[net].v_range else None
            if v_lo and v_lo > 0 and drop_mv > 30.0 * v_lo:  # >3% rail drop on a single path
                add("VIOLATION", bname, "pcb-copper-drop",
                    f"{short(net)}: copper R={r_mohm:.1f} mOhm drops {drop_mv:.1f} mV (>3% of {v_lo:g} V) at {total_i:.2f} A")
            else:
                add("INFO", bname, "pcb-copper-backannotate",
                    f"{short(net)}: R_cu={r_mohm:.2f} mOhm -> {drop_mv:.1f} mV, {total_i * total_i * r_ohm * 1e3:.1f} mW at {total_i:.2f} A")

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
            if lp.get("max_l_nh") is not None and l_nh > float(lp["max_l_nh"]):
                add("VIOLATION", b["name"], "loop-inductance",
                    f"loop '{lp.get('name', '?')}': perimeter {perim_mm:.1f} mm -> ~{l_nh:.1f} nH > max {float(lp['max_l_nh']):g} nH")
            if lp.get("di_dt_a_ns") is not None and b.get("in"):
                v_spike = l_nh * float(lp["di_dt_a_ns"])  # nH * A/ns = V!
                v_in_hi = _block_v_range(g, str(b["in"]))[1]
                v_peak = v_in_hi + v_spike
                # Compare against primary switch/IC voltage rating
                prim = b.get("ic") or b.get("part") or b.get("high") or (b.get("high_fets") or [None])[0]
                v_lim = None
                if prim and prim in g.nodes:
                    lim = g.nodes[prim].limits
                    v_lim = lim.get("vds_max") or lim.get("vin_max") or lim.get("v_abs_max")
                if v_lim is not None and v_peak > float(v_lim):
                    add("VIOLATION", b["name"], "pcb-ringing-overvoltage",
                        f"loop '{lp.get('name', '?')}': V_in({v_in_hi:g} V) + L*di/dt({l_nh:.1f} nH * {lp['di_dt_a_ns']:g} A/ns = {v_spike:.1f} V) = {v_peak:.1f} V > {prim} limit {float(v_lim):g} V")
                elif v_lim is not None:
                    add("INFO", b["name"], "loop-ringing-ok",
                        f"loop '{lp.get('name', '?')}': ~{l_nh:.1f} nH ({perim_mm:.1f} mm) -> V_peak={v_peak:.1f} V <= {float(v_lim):g} V")

    hv_checked = _check_hv_clearance(g, board, add) if target_block is None else 0
    return paths_checked, loops_checked, hv_checked


def _run_single_fault_fmea(g: BoardGraph, target_block: str | None, add) -> int:
    """Inject single open/short faults into feedback and MNA voltage dividers and check if downstream parts survive."""
    sol = getattr(g, "solution", {}) or {}
    selected = [b for b in g.blocks if target_block is None or b["name"] == target_block]
    explicit_targets = set(g.spec.get("fmea_targets") or [])
    faults_tested = 0

    # 1. Feedback divider open/short FMEA on buck/boost regulators:
    #    If lower FB resistor opens -> V_out drops to V_ref (fail-safe).
    #    If upper FB resistor opens or lower FB shorts -> V_FB=0 -> V_out runs away up to V_in,max (buck)!
    for b in selected:
        if b["type"] != "buck" or not b.get("ic") or b["ic"] not in g.nodes:
            continue
        ic = b["ic"]
        hit = g.coil_of(b)
        if not hit:
            continue
        out_net = hit[2]
        fb = g.nodes[ic].pin_net(r"V?(FB|ADJ|SENSE)\d?")
        if not fb or fb == out_net:
            continue
        top_r = [t.ref for t in g.nets[fb].terminals if g.nodes[t.ref].is_a("R") and out_net in g.nodes[t.ref].other_nets(fb)]
        low_r = [t.ref for t in g.nets[fb].terminals if g.nodes[t.ref].is_a("R") and any(is_ground(x) for x in g.nodes[t.ref].other_nets(fb))]
        if len(top_r) == 1 and len(low_r) == 1:
            faults_tested += 1
            v_in_hi = _block_v_range(g, str(b["in"]))[1]
            # Check if any clamp protects out_net below downstream v_abs_max
            clamps = [blk for blk in g.blocks if blk["type"] == "clamp" and blk.get("in") and g.resolve_net(str(blk["in"])) == out_net]
            v_fault = v_in_hi
            if clamps:
                c_lims = [g.nodes[c["part"]].limits.get("vc_max") for c in clamps if c.get("part") in g.nodes]
                c_lims = [float(x) for x in c_lims if x is not None]
                if c_lims:
                    v_fault = min(v_fault, min(c_lims))
            # Check downstream capacitors & parts with v_abs_max on out_net
            victims: list[str] = []
            for t in g.nets[out_net].terminals:
                cn = g.nodes[t.ref]
                if t.ref == ic:
                    continue
                v_abs = cn.limits.get("v_abs_max")
                if v_abs is not None and v_fault > float(v_abs):
                    victims.append(f"{t.ref} (abs_max {float(v_abs):g}V)")
                elif cn.is_a("C"):
                    rm = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*V(?:DC)?(?![A-Za-z])", cn.value.replace(",", "."))
                    if rm and v_fault > float(rm[1]):
                        victims.append(f"{t.ref} ({rm[1]}V cap)")
            if victims:
                lv = "VIOLATION" if (top_r[0] in explicit_targets or low_r[0] in explicit_targets) else "REVIEW"
                add(lv, b["name"], "fmea-fb-open-overvoltage",
                    f"single fault ({top_r[0]} open or {low_r[0]} short) drives {short(out_net)} toward {v_fault:g} V -> exceeds {', '.join(victims[:4])}")

    # 2. MNA passive divider lower-leg open FMEA (e.g. battery voltage sense divider losing GND leg -> MCU ADC clamp current!)
    if sol.get("corners"):
        c1 = sol["corners"][1]
        fixed_v = c1["volts"]
        base_mna_v = c1["mna_volts"]
        # Find ground-tied resistors connected to an MNA-solved intermediate net with a clamped IC pin
        cand_low_res: list[tuple[str, str]] = []
        for ref, cn in sorted(g.nodes.items()):
            if not cn.is_a("R") or len(cn.pins) != 2:
                continue
            ends = [p.net for p in cn.pins.values()]
            if any(is_ground(x) for x in ends):
                other = [x for x in ends if not is_ground(x)]
                if len(other) == 1 and other[0] in base_mna_v and other[0] not in fixed_v:
                    if not explicit_targets or ref in explicit_targets or any(
                        _pin_spec_for(g.nodes[t.ref], t).get("domain") for t in g.nets[other[0]].terminals
                    ):
                        cand_low_res.append((ref, other[0]))

        for r_low, mid_net in cand_low_res:
            # Inject open-circuit fault on r_low and re-solve MNA
            fault_v, _, _ = solve_linear_mna(g, fixed_v, resistor_override={r_low: math.inf})
            if mid_net not in fault_v:
                continue
            faults_tested += 1
            v_mid_fault = fault_v[mid_net]
            # Compute Thevenin source resistance looking back from mid_net to fixed rails (parallel upper resistors)
            r_up_inv = 0.0
            for t in g.nets[mid_net].terminals:
                cn = g.nodes[t.ref]
                if t.ref == r_low or not cn.is_a("R") or len(cn.pins) != 2:
                    continue
                rv = ohms(cn.value)
                if rv and rv > 0:
                    r_up_inv += 1.0 / rv
            r_th = (1.0 / r_up_inv) if r_up_inv > 0 else 1.0

            # Check every IC pin with domain/v_abs_max on mid_net
            for t in g.nets[mid_net].terminals:
                cn = g.nodes[t.ref]
                ps = _pin_spec_for(cn, t)
                if not ps:
                    continue
                dom = ps.get("domain")
                v_clamp = None
                if dom:
                    try:
                        dnet = g.resolve_net(str(dom))
                        if g.nets[dnet].v_range:
                            v_clamp = g.nets[dnet].v_range[0] + float(ps.get("domain_plus_v", 0.3))
                    except Uncheckable:
                        pass
                if ps.get("v_abs_max") is not None:
                    v_clamp = min(v_clamp, float(ps["v_abs_max"])) if v_clamp is not None else float(ps["v_abs_max"])
                if v_clamp is not None and v_mid_fault > v_clamp + 1e-6:
                    clamp_max_ma = float(ps.get("clamp_max_ma", 2.0))
                    i_ma = 1e3 * (v_mid_fault - v_clamp) / max(r_th, 1.0)
                    if i_ma > clamp_max_ma:
                        add("VIOLATION", target_block or "board", "fmea-divider-open-clamp",
                            f"single fault ({r_low} open): {short(mid_net)} rises to {v_mid_fault:.1f} V -> {t.ref}.{t.pin} ESD clamp sees {i_ma:.2f} mA (via R_th={r_th:g} ohm) > {clamp_max_ma:g} mA limit")
                    else:
                        add("INFO", target_block or "board", "fmea-divider-open-safe",
                            f"single fault ({r_low} open): {short(mid_net)} rises to {v_mid_fault:.1f} V, limited by R_th={r_th:g} ohm to {i_ma:.2f} mA <= {clamp_max_ma:g} mA")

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
        add("INFO", target_block or "board", "pcb-not-supplied", "no --board .kicad_pcb given: PCB copper back-annotation and loop L*di/dt skipped (schematic-stage FMEA still runs)")

    faults_tested = _run_single_fault_fmea(g, target_block, add)

    cov = f"pcb_paths={paths_checked}, critical_loops={loops_checked}, hv_nets={hv_checked}, single_faults={faults_tested}"
    return _summarize("c7_pcb_and_fmea", "C7 PCB Parasitic Back-Annotation & Single-Fault FMEA", findings, cov)
