#!/usr/bin/env python3
"""DC resistance of a copper net including pours, vias, and pads (stdlib only, EXPERIMENTAL).

Usage: copper_solver.py <board.kicad_pcb> <rules.json> --outer-oz 1 --inner-oz 0.5 [--grid-mm 0.2]
rules.json: {"rules": [{"net": "/VOUT", "a": ["Q1.5", "Q1.6"], "b": ["J1.3"], "current_a": 3, "max_drop_mv": 50}]}

Method: square-grid sheet conductance, vias as barrel resistors, pads as equipotentials, conjugate gradient.
Each net is solved on two grids; the spread is printed as the numerical error band and the worse value is judged.
Reports drop, the most loaded via (parallel vias never share equally), and the 0.5 mm averaged current density,
because a short neck barely changes total resistance yet can overheat.
Not modeled: AC effects, self-heating, pad/lead resistance. Close a marginal result with a bench measurement.
Exit codes: 0 clean | 1 violation | 2 uncheckable.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import pcb_audit as pa
from netlist_rules import Uncheckable
from pcb_calc import ipc2221_current

OZ_MM = 0.0348


def pad_polygon(p: pa.Pad) -> list[tuple[float, float]]:
    a = math.radians(p.angle_deg)
    c, s = math.cos(a), math.sin(a)
    w, h = p.sx / 2, p.sy / 2
    return [(p.wx + x * c + y * s, p.wy - x * s + y * c) for x, y in ((-w, -h), (w, -h), (w, h), (-w, h))]


def physical_order(layers: list[str]) -> list[str]:
    inner = sorted((x for x in layers if x.startswith("In")), key=lambda q: int(re.sub(r"\D", "", q)))
    return [x for x in ("F.Cu",) if x in layers] + inner + [x for x in ("B.Cu",) if x in layers]


def split_tracks(board: Any, pads: list[Any], vias: list[Any], whole: list[Any], others: list[Any] | None = None) -> list[Any]:
    """Cut each track in 'whole' where a pad, a via, or a track of the same net ('others', default: whole) joins it."""
    segs = []
    for s in whole:
        dx, dy = s.x2 - s.x1, s.y2 - s.y1
        size = math.hypot(dx, dy)
        touch = [(p.wx, p.wy) for p in pads if s.layer in p.layers] + [(v.x, v.y) for v in vias if s.layer in pa._via_layer_set(v, board.copper_layers)]
        for t in others or whole:
            if t is not s and t.layer == s.layer:
                touch += [(t.x1, t.y1), (t.x2, t.y2)]
                if pa._cross(s, t):
                    k = ((t.x1 - s.x1) * (t.y2 - t.y1) - (t.y1 - s.y1) * (t.x2 - t.x1)) / (dx * (t.y2 - t.y1) - dy * (t.x2 - t.x1))
                    touch.append((s.x1 + k * dx, s.y1 + k * dy))
        marks = [0.0]
        for x, y in touch if size else []:
            k = ((x - s.x1) * dx + (y - s.y1) * dy) / size ** 2
            if 0 < k < 1 and math.dist((x, y), (s.x1 + k * dx, s.y1 + k * dy)) <= max(s.width, 1.0) / 2:
                marks.append(k)
        marks.sort()
        marks = [k for i, k in enumerate(marks) if i == 0 or (k - marks[i - 1]) * size > 0.05] + [1.0]
        segs += [pa.Segment(s.layer, s.x1 + a * dx, s.y1 + a * dy, s.x1 + b * dx, s.y1 + b * dy, s.width, s.net) for a, b in zip(marks, marks[1:])]
    return segs


def copper_capacity(board: Any, net: str, src: list[str], wants: list[tuple[list[str], float]], oz: tuple[float, float], rise: float) -> tuple[float, str]:
    """Largest factor by which all consumer currents could grow before some set of tracks and vias is full (maximum flow).

    Every track and via is a node whose capacity is its IPC-2221 current; pads are unlimited. Shared trunks, parallel
    tracks, vias in series, and different copper weights per layer all follow from that. Returns (factor, tightest copper).
    """
    pads = [p for fp in board.footprints.values() for p in fp.pads if p.net == net]
    vias = [v for v in board.vias if v.net == net]
    whole = [s for s in board.segments if s.net == net]
    segs = split_tracks(board, pads, vias, whole)
    items: list[tuple[float, str]] = [(math.inf, "")] * len(pads)
    for s in segs:
        inner = s.layer not in ("F.Cu", "B.Cu")
        area = s.width * oz[1 if inner else 0] * 0.0348 / 0.00064516
        items.append((ipc2221_current(area, rise, 0.024 if inner else 0.048), f"{s.width:.2f} mm track at ({s.x1:.1f}, {s.y1:.1f}) {s.layer}"))
    for v in vias:
        items.append((ipc2221_current(math.pi * (v.drill + 0.018) * 0.018 / 0.00064516, rise, 0.024), f"{v.drill:.2f} mm via at ({v.x:.1f}, {v.y:.1f})"))
    np, ns = len(pads), len(segs)
    link: dict[int, set[int]] = defaultdict(set)

    def join(a: int, b: int) -> None:
        link[a].add(b)
        link[b].add(a)

    near = lambda x, y, s: pa._pt_seg_dist(x, y, s.x1, s.y1, s.x2, s.y2)[0]
    for i, p in enumerate(pads):
        for j, q in enumerate(pads[:i]):
            if p.layers & q.layers and (pa._pt_rot_rect_dist(p.wx, p.wy, q) <= 0 or pa._pt_rot_rect_dist(q.wx, q.wy, p) <= 0 or (p.ref, p.num) == (q.ref, q.num)):
                join(i, j)
        for j, v in enumerate(vias):
            if pa._pt_rot_rect_dist(v.x, v.y, p) <= v.size / 2 and p.layers & set(pa._via_layer_set(v, board.copper_layers)):
                join(i, np + ns + j)
        for j, s in enumerate(segs):
            if s.layer in p.layers and near(p.wx, p.wy, s) <= math.hypot(p.sx, p.sy) / 2:
                n = max(1, math.ceil(math.hypot(s.x2 - s.x1, s.y2 - s.y1) / 0.1))
                if any(pa._pt_rot_rect_dist(s.x1 + (s.x2 - s.x1) * m / n, s.y1 + (s.y2 - s.y1) * m / n, p) <= 0.025 for m in range(n + 1)):
                    join(i, np + j)
    for i, s in enumerate(segs):
        for j, t in enumerate(segs[:i]):
            if s.layer == t.layer and (min(near(s.x1, s.y1, t), near(s.x2, s.y2, t)) <= t.width / 2 or min(near(t.x1, t.y1, s), near(t.x2, t.y2, s)) <= s.width / 2 or pa._cross(s, t)):
                join(np + i, np + j)
        for j, v in enumerate(vias):
            if s.layer in pa._via_layer_set(v, board.copper_layers) and near(v.x, v.y, s) <= max(v.size, s.width) / 2:
                join(np + i, np + ns + j)
    for i, v in enumerate(vias):
        for j, w in enumerate(vias[:i]):
            if math.dist((v.x, v.y), (w.x, w.y)) <= min(v.size, w.size) / 2:
                join(np + ns + i, np + ns + j)

    index = defaultdict(list)
    for i, p in enumerate(pads):
        index[f"{p.ref}.{p.num}"].append(i)
    start = [i for name in src for i in index[name]]
    goals = [([i for name in names for i in index[name]], amps) for names, amps in wants]
    if not start or any(not g for g, _ in goals):
        return 0.0, ""
    # Node i becomes i_in = 2i and i_out = 2i + 1; S and T follow, then one node per consumer.
    top, end = 2 * len(items), 2 * len(items) + 1
    factor, tight = 1e9, ""
    for _ in range(40):  # each round moves to the cut that is actually full, so this ends after a few steps
        cap: dict[int, dict[int, float]] = defaultdict(dict)
        for i, (c, _) in enumerate(items):
            cap[2 * i][2 * i + 1] = min(c, 1e12)
            cap[2 * i + 1].setdefault(2 * i, 0.0)
            for j in link[i]:
                cap[2 * i + 1][2 * j] = 1e12
                cap[2 * j].setdefault(2 * i + 1, 0.0)
        for i in start:
            cap[top][2 * i] = 1e12
            cap[2 * i].setdefault(top, 0.0)
        for k, (nodes, amps) in enumerate(goals):
            for i in nodes:
                cap[2 * i + 1][end + 1 + k] = 1e12
                cap[end + 1 + k].setdefault(2 * i + 1, 0.0)
            cap[end + 1 + k][end] = amps * factor
            cap[end].setdefault(end + 1 + k, 0.0)
        while True:  # shortest augmenting paths
            before, queue = {top: top}, [top]
            for u in queue:
                if u == end:
                    break
                for w, c in cap[u].items():
                    if c > 1e-9 and w not in before:
                        before[w] = u
                        queue.append(w)
            if end not in before:
                break
            path, u = [], end
            while u != top:
                path.append((before[u], u))
                u = before[u]
            push = min(cap[a][b] for a, b in path)
            for a, b in path:
                cap[a][b] -= push
                cap[b][a] = cap[b].get(a, 0.0) + push
        starved = [amps for k, (_, amps) in enumerate(goals) if end + 1 + k not in before]
        if not starved:
            break
        full = [items[i] for i in range(len(items)) if 2 * i in before and 2 * i + 1 not in before]
        factor = sum(c for c, _ in full) / sum(starved)
        tight = " + ".join(name for _, name in sorted(full)[:3]) + (f" + {len(full) - 3} more" if len(full) > 3 else "")
        if factor <= 0:
            return 0.0, ""
    return factor, tight


class Net:
    """Copper geometry of one net: polygons (mark 1 copper, 2 source, 3 and up sinks), tracks, and barrels."""

    def __init__(self, board: pa.Board, net: str, a: list[str], b: list[str] | list[list[str]], min_width: float) -> None:
        """b: the pads of one load, or one list of pads per load."""
        loads = [set(x) for x in b] if b and not isinstance(b[0], str) else [set(b)]
        ends = set(a).union(*loads)
        self.layers = physical_order(board.copper_layers)
        ix = {n: i for i, n in enumerate(self.layers)}
        self.polys: list[tuple[int, int, list[tuple[float, float]]]] = []
        # Tracks the grid cannot draw become plain resistors between their ends, so they are cut wherever something joins them
        mine = [s for s in board.segments if s.net == net and s.layer in ix]
        pads = [p for fp in board.footprints.values() for p in fp.pads if p.net == net]
        cut = split_tracks(board, pads, [v for v in board.vias if v.net == net], [s for s in mine if s.width < min_width - 1e-9], mine)
        self.segs = [(ix[s.layer], s.x1, s.y1, s.x2, s.y2, s.width) for s in mine if s.width >= min_width - 1e-9]
        self.wires = [(ix[s.layer], s.x1, s.y1, s.x2, s.y2, s.width) for s in cut]
        # A track or via that touches a wire beside its centre line meets it through a short piece of that wire's copper
        corners = {(w[0], x, y, w[5]) for w in self.wires for x, y in (w[1:3], w[3:5])}
        touch = {(ix[s.layer], x, y, s.width / 2) for s in mine for x, y in ((s.x1, s.y1), (s.x2, s.y2))}
        touch |= {(k, v.x, v.y, v.size / 2) for v in board.vias if v.net == net for k in range(len(ix))}
        for lyr, x, y, reach in touch:
            beside = sorted((math.hypot(cx - x, cy - y), cx, cy, w) for cl, cx, cy, w in corners if cl == lyr and abs(cx - x) < 3 and abs(cy - y) < 3)
            self.wires += [(lyr, x, y, cx, cy, w) for far, cx, cy, w in beside if 0.02 < far <= reach + w / 2][:3]
        self.vias: list[tuple[float, float, float, float, int, int]] = []
        for v in board.vias:
            if v.net == net:
                i, j = sorted((ix.get(v.layers[0], 0), ix.get(v.layers[1], len(ix) - 1)))
                self.vias.append((v.x, v.y, v.drill, v.size, i, j))
        self.poured = False
        for z in board.zones:
            if z.net == net:
                for lyr, pts in z.polygons:
                    self.polys.append((1, ix[lyr], pts))
                    self.poured = True
        found = set()
        for fp in board.footprints.values():
            for p in fp.pads:
                if p.net != net:
                    continue
                lys = [ix[x] for x in p.layers if x in ix]
                names = {f"{p.ref}.{p.num}", f"{p.ref}.{p.pinfunction}"}
                mark = 2 if names & set(a) else next((3 + k for k, x in enumerate(loads) if names & x), 1)
                found |= names & ends
                extra = [pts for pts, _ in p.outline[1:] if len(pts) > 2]  # custom pads: the anchor alone misses most of a power tab
                self.polys += [(mark, k, pts) for k in lys for pts in [pad_polygon(p), *extra]]
                if len(lys) > 1:
                    if p.drill > 0:
                        if p.drill_y > 0 and abs(p.drill_y - p.drill) > 1e-6:
                            w, length = min(p.drill, p.drill_y), max(p.drill, p.drill_y)
                            drill_eq = w + 2.0 * (length - w) / math.pi  # oval slot perimeter equivalent diameter
                        else:
                            drill_eq = p.drill
                    else:
                        drill_eq = 0.6 * min(p.sx, p.sy)  # fallback only when drill is absent
                    self.vias.append((p.wx, p.wy, drill_eq, min(p.sx, p.sy), min(lys), max(lys)))
        if lost := ends - found:
            raise Uncheckable(f"pin(s) not on net {net}: {', '.join(sorted(lost))}")


class TooManyCells(Uncheckable):
    """The grid is too fine for the budget; a coarser one may still work."""


def solve(net: Net, h: float, thick: list[float], rho: float, plating: float, board_mm: float, max_cells: int, loads: list[float] | None = None):
    """Return (ohm, (largest via share, x, y), (relative density per A, x, y, layer), worst load).

    Without loads all sinks are tied together. With loads (shares of the total current, one per sink group) each group draws
    its own part at one potential (a soldered lead is), so a small load near the source does not hide the drop at a far one;
    ohm is then that of the worst group.
    """
    area = sum(abs(sum(q[i - 1][0] * q[i][1] - q[i][0] * q[i - 1][1] for i in range(len(q)))) / 2.0 for _, _, q in net.polys)
    if area / h ** 2 > 3 * max_cells:  # far over budget even if most of it is not connected: do not draw it first
        raise TooManyCells(f"about {area / h ** 2:.0f} cells at {h:g} mm grid (> {max_cells}); raise --grid-mm or --max-cells")
    xs = [x for _, _, q in net.polys for x, _ in q] + [s[i] + d * s[5] for s in net.segs for i in (1, 3) for d in (-1, 1)] + [s[i] for s in net.wires for i in (1, 3)]
    ys = [y for _, _, q in net.polys for _, y in q] + [s[i] + d * s[5] for s in net.segs for i in (2, 4) for d in (-1, 1)] + [s[i] for s in net.wires for i in (2, 4)]
    x0, y0 = min(xs) - 2 * h, min(ys) - 2 * h
    nx, ny, nl = int((max(xs) - x0) / h) + 4, int((max(ys) - y0) / h) + 4, len(thick)
    pl = nx * ny
    m = bytearray(pl * nl)
    for mark, lyr, pts in net.polys:
        rows: dict[int, list[float]] = defaultdict(list)
        for i in range(len(pts)):
            (ax, ay), (bx, by) = pts[i - 1], pts[i]
            if ay == by:
                continue
            lo, hi = sorted((ay, by))
            for j in range(max(0, math.ceil((lo - y0) / h - 0.5)), min(ny, math.ceil((hi - y0) / h - 0.5))):
                rows[j].append(ax + (y0 + (j + 0.5) * h - ay) * (bx - ax) / (by - ay))
        drawn = False
        for j, cut in rows.items():
            cut.sort()
            base = (lyr * ny + j) * nx
            for a, b in zip(cut[::2], cut[1::2]):
                for i in range(base + max(0, math.ceil((a - x0) / h - 0.5)), base + math.ceil((b - x0) / h - 0.5)):
                    drawn = True
                    if mark > m[i]:
                        m[i] = mark
        if mark >= 2 and not drawn:  # a pad narrower than the grid can fall between cell centres: it still is one cell
            i = (lyr * ny + int((sum(y for _, y in pts) / len(pts) - y0) / h)) * nx + int((sum(x for x, _ in pts) / len(pts) - x0) / h)
            m[i] = max(m[i], mark)
    for lyr, ax, ay, bx, by, w in net.segs:
        r = w / 2
        for j in range(int((min(ay, by) - r - y0) / h), int((max(ay, by) + r - y0) / h) + 1):
            for i in range(int((min(ax, bx) - r - x0) / h), int((max(ax, bx) + r - x0) / h) + 1):
                if pa._pt_seg_dist(x0 + (i + 0.5) * h, y0 + (j + 0.5) * h, ax, ay, bx, by)[0] <= r:
                    z = (lyr * ny + j) * nx + i
                    m[z] = m[z] or 1

    wires, thin_cells = [], set()
    spot = lambda lyr, x, y: (lyr * ny + int((y - y0) / h)) * nx + int((x - x0) / h)

    def joined(p: int, q: int) -> bool:
        """The drawn cells p and q share an edge, or a drawn cell beside both: no wire is needed between them."""
        side, line = (q - p + nx // 2) % nx - nx // 2, round((q - p) / nx)
        return bool(m[p] and m[q]) and (p == q or abs(side) + abs(line) == 1 or (abs(side) == abs(line) == 1 and bool(m[p + side] or m[p + line * nx])))

    for lyr, ax, ay, bx, by, w in net.wires:
        # Only the stretches outside drawn copper are wire; inside a pour that copper is counted already
        size = math.hypot(bx - ax, by - ay)
        n = max(1, math.ceil(size / (h / 2)))
        path = [spot(lyr, ax + (bx - ax) * k / n, ay + (by - ay) * k / n) for k in range(n + 1)]
        k = 0
        while k < n:
            e = k + 1
            while e < n and not m[path[e]]:
                e += 1
            if path[k] != path[e] and not (e == k + 1 and joined(path[k], path[e])):
                mid = (k + e) / 2 / n
                wires.append((path[k], path[e], w * thick[lyr] * n / (rho * size * (e - k)), w, lyr, ax + (bx - ax) * mid, ay + (by - ay) * mid))
                thin_cells |= {z for z in (path[k], path[e]) if not m[z]}
            k = e
    for z in thin_cells:
        m[z] = 1

    def disk(v, r: float) -> list[int]:
        cells = [j * nx + i for j in range(int((v[1] - r - y0) / h), int((v[1] + r - y0) / h) + 1)
                 for i in range(int((v[0] - r - x0) / h), int((v[0] + r - x0) / h) + 1)
                 if math.hypot(x0 + (i + 0.5) * h - v[0], y0 + (j + 0.5) * h - v[1]) <= r]
        return cells or [int((v[1] - y0) / h) * nx + int((v[0] - x0) / h)]

    links: dict[int, list[tuple[int, float]]] = defaultdict(list)
    barrels = []
    dz = board_mm / max(1, nl - 1)
    for k, v in enumerate(net.vias):
        for lyr in range(v[4], v[5] + 1):
            for z in disk(v, min(v[3] / 2, v[2] / 2 + 0.05)):
                m[lyr * pl + z] = m[lyr * pl + z] or 1
        ring = disk(v, max(v[2] / 2, 0.75 * h))
        g = math.pi * (v[2] + plating) * plating / (rho * dz) / len(ring)
        for lyr in range(v[4], v[5]):
            for z in ring:
                p, q = lyr * pl + z, (lyr + 1) * pl + z
                if m[p] and m[q]:
                    links[p].append((q, g))
                    links[q].append((p, g))
                    barrels.append((k, lyr, p, q, g))
    for p, q, g, *_ in wires:
        links[p].append((q, g))
        links[q].append((p, g))
    sheet = [t / rho for t in thick]

    def around(z: int) -> list[tuple[int, float]]:
        g = sheet[z // pl]
        out = [(q, g) for q in (z - 1, z + 1, z - nx, z + nx) if 0 <= q < len(m) and m[q] and not (z in thin_cells and q in thin_cells)]
        return out + links[z] if z in links else out

    stack = [z for z in range(len(m)) if m[z] == 2]
    seen = set(stack)
    while stack:
        for q, _ in around(stack.pop()):
            if q not in seen:
                seen.add(q)
                stack.append(q)
    groups: dict[int, list[int]] = defaultdict(list)
    for z in seen:
        if m[z] >= 3:
            groups[m[z] - 3].append(z)
    if not groups or (loads and len(groups) < len(loads)):
        return None
    free = [z for z in sorted(seen) if m[z] == 1]
    if len(free) > max_cells:
        raise TooManyCells(f"{len(free)} cells at {h:g} mm grid (> {max_cells}); raise --grid-mm or --max-cells")
    pos = {z: i for i, z in enumerate(free)}
    n = len(free)
    nodes = [[z] for z in free]
    if loads:
        nodes += [groups[k] for k in range(len(loads))]
        pos.update((z, n + k) for k in range(len(loads)) for z in groups[k])
        n += len(loads)
    diag, rhs, nbr = [0.0] * n, [0.0] * n, []
    for k, cells in enumerate(nodes):
        row = []
        for z in cells:
            for q, g in around(z):
                if pos.get(q) == k:
                    continue
                diag[k] += g
                if q in pos:
                    row.append((pos[q], g))
                elif m[q] == 2 and not loads:
                    rhs[k] += g
        nbr.append(row)
    if loads:
        rhs[len(free):] = loads
    # Conjugate gradients with a modified incomplete Cholesky factor: several times fewer steps than diagonal scaling on long thin copper
    low = [[(q, g) for q, g in row if q < k] for k, row in enumerate(nbr)]
    high = [[(q, g) for q, g in row if q > k] for k, row in enumerate(nbr)]
    reach = [sum(g for _, g in row) for row in high]
    piv = [0.0] * n
    for k in range(n):
        piv[k] = max(diag[k] - sum(g * (g + 0.95 * (reach[q] - g)) / piv[q] for q, g in low[k]), 0.01 * diag[k])

    def relax(v: list[float]) -> list[float]:
        y = [0.0] * n
        for k in range(n):
            t = v[k]
            for q, g in low[k]:
                t += g * y[q]
            y[k] = t / piv[k]
        for k in range(n - 1, -1, -1):
            if high[k]:
                t = 0.0
                for q, g in high[k]:
                    t += g * y[q]
                y[k] += t / piv[k]
        return y

    u, r = [0.0] * n, rhs[:]
    p = relax(r)
    rz = first = sum(a * b for a, b in zip(r, p))
    for _ in range(20000):
        if rz <= first * 1e-10:  # energy norm squared, so the resistance is good to about 1e-10 as well
            break
        ap = [diag[i] * p[i] - sum(g * p[q] for q, g in nbr[i]) for i in range(n)]
        al = rz / sum(a * b for a, b in zip(p, ap))
        u = [a + al * b for a, b in zip(u, p)]
        r = [a - al * b for a, b in zip(r, ap)]
        z = relax(r)
        nxt = sum(a * b for a, b in zip(r, z))
        p = [a + nxt / rz * c for a, c in zip(z, p)]
        rz = nxt
    else:
        raise Uncheckable("solver did not converge")
    if loads:  # u is the voltage lost per ampere of the whole rail
        volt = lambda z: 0.0 if m[z] == 2 else -u[pos[z]]
        amps = 1.0
        ohm, worst = max((u[pos[cells[0]]], k) for k, cells in groups.items())
    else:
        volt = lambda z: 1.0 if m[z] == 2 else 0.0 if m[z] >= 3 else u[pos[z]]
        amps = sum(g * (1.0 - volt(q)) for z in seen if m[z] == 2 for q, g in around(z) if m[q] != 2)
        ohm, worst = 1.0 / amps, 0
    share: dict[tuple[int, int], float] = defaultdict(float)
    for k, lyr, a, b, g in barrels:
        if a in seen and b in seen:
            share[k, lyr] += g * (volt(a) - volt(b)) / amps
    top = max(((abs(c), net.vias[k][0], net.vias[k][1]) for (k, _), c in share.items()), default=(0.0, 0.0, 0.0))

    def flow(z: int) -> tuple[float, float]:
        g, v = sheet[z // pl], volt(z)
        f = [g * (v - volt(q)) if m[q] and q in seen and q not in thin_cells else 0.0 for q in (z + 1, z - 1, z + nx, z - nx)]
        return (f[0] - f[1]) / 2 / amps / h, (f[2] - f[3]) / 2 / amps / h

    vec = {z: flow(z) for z in free if z not in thin_cells}  # thin tracks are judged as wires below
    w = max(1, round(0.25 / h))
    peak = (0.0, 0.0, 0.0, 0)
    for z in vec:
        near = [vec[q] for dj in range(-w, w + 1) for di in range(-w, w + 1) if (q := z + di + dj * nx) in vec]
        dens = math.hypot(sum(a for a, _ in near), sum(b for _, b in near)) / len(near) / (thick[z // pl] / OZ_MM)
        if dens > peak[0]:
            peak = (dens, x0 + (z % pl % nx + 0.5) * h, y0 + (z % pl // nx + 0.5) * h, z // pl)
    for p, q, g, w_mm, lyr, x, y in wires:
        if p in seen and q in seen and (dens := abs(g * (volt(p) - volt(q))) / amps / w_mm / (thick[lyr] / OZ_MM)) > peak[0]:
            peak = (dens, x, y, lyr)
    return ohm, top, peak, worst


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("board")
    ap.add_argument("rules")
    ap.add_argument("--outer-oz", type=float, required=True, help="Finished outer copper weight on the fab order")
    ap.add_argument("--inner-oz", type=float, required=True, help="Finished inner copper weight (many fabs default to 0.5)")
    ap.add_argument("--grid-mm", type=float, default=0.2, help="Fine grid; the coarse check uses 1.5x (default 0.2)")
    ap.add_argument("--temp-c", type=float, default=60.0)
    ap.add_argument("--plating-um", type=float, default=18.0, help="Via barrel plating (default 18)")
    ap.add_argument("--board-mm", type=float, default=1.6)
    ap.add_argument("--max-via-a", type=float, default=1.3, help="Limit per via, from pcb_calc.py via (default 1.3 A)")
    ap.add_argument("--max-density", type=float, default=15.0, help="A per mm width per oz, 0.5 mm average (default 15)")
    ap.add_argument("--max-cells", type=int, default=60000)
    args = ap.parse_args()
    if min(args.outer_oz, args.inner_oz, args.grid_mm, args.plating_um, args.board_mm, args.max_via_a, args.max_density, args.max_cells) <= 0:
        print("UNCHECKABLE: numeric options must be > 0")
        return 2
    try:
        board = pa.load_board(Path(args.board), all_zone_layers=True)
        rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
        rules = rules.get("rules") if isinstance(rules, dict) else rules
        if not isinstance(rules, list) or not rules:
            raise Uncheckable("rules list is empty or malformed")
    except (OSError, ValueError, Uncheckable) as exc:
        print(f"UNCHECKABLE: {exc}")
        return 2
    rho = 1.724e-5 * (1 + 0.00393 * (args.temp_c - 20))
    bad = missing = 0
    for rule in rules:
        try:
            name, amps, limit = str(rule["net"]), float(rule["current_a"]), float(rule["max_drop_mv"])
            a, b = ([v] if isinstance(v, str) else list(v) for v in (rule["a"], rule["b"]))
            net = Net(board, name, a, b, 3 * args.grid_mm)
            if any(z.net == name and not z.polygons for z in board.zones):
                raise Uncheckable(f"unfilled zone on {name}: refill zones first")
            thick = [OZ_MM * (args.outer_oz if x in ("F.Cu", "B.Cu") else args.inner_oz) for x in net.layers]
            runs = [solve(net, g, thick, rho, args.plating_um / 1000, args.board_mm, args.max_cells) for g in (args.grid_mm, 1.5 * args.grid_mm)]
        except (KeyError, TypeError, ValueError, Uncheckable) as exc:
            print(f"UNCHECKABLE {rule.get('net') if isinstance(rule, dict) else rule}: {exc!r}" if isinstance(exc, (KeyError, TypeError)) else f"UNCHECKABLE {rule.get('net')}: {exc}")
            missing += 1
            continue
        if runs[0] is None:
            print(f"VIOLATION {name}: no copper path from {', '.join(a)} to {', '.join(b)}")
            bad += 1
            continue
        fine, coarse = runs[0], runs[1] or runs[0]
        ohm = max(fine[0], coarse[0])
        band = 100 * abs(fine[0] - coarse[0]) / fine[0]
        drop, (vs, vx, vy), (dens, dx, dy, dl) = ohm * amps * 1000, fine[1], max(fine[2], coarse[2])
        why = []
        if drop > limit:
            why.append(f"drop > {limit:g} mV")
        if vs * amps > args.max_via_a:
            why.append(f"via > {args.max_via_a:g} A")
        if dens * amps > args.max_density:
            why.append(f"density > {args.max_density:g} A/mm/oz")
        bad += bool(why)
        print(
            f"{'VIOLATION' if why else 'OK'} {name} {a[0]}->{b[0]} | R={ohm * 1000:.3f} mOhm (grid spread {band:.0f}%) | dV={drop:.1f} mV at {amps:g} A | "
            f"worst via {vs * amps:.2f} A ({100 * vs:.0f}%) at ({vx:.2f},{vy:.2f}) | peak {dens * amps:.1f} A/mm/oz at ({dx:.2f},{dy:.2f}) {net.layers[dl]}"
            + (f" | {'; '.join(why)}" if why else "")
        )
        if net.wires:
            print(f"NOTE {name}: {len(net.wires)} track piece(s) thinner than {3 * args.grid_mm:g} mm counted as plain resistors")
        if band > 15:
            print(f"NOTE {name}: grid spread {band:.0f}% -> rerun with a smaller --grid-mm before relying on this number")
    print(f"COPPER SOLVER (experimental): {len(rules)} rules | {bad} violations | {missing} uncheckable")
    return 1 if bad else (2 if missing else 0)


if __name__ == "__main__":
    raise SystemExit(main())
