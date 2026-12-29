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

import pcb_audit as pa

OZ_MM = 0.0348


class Uncheckable(Exception):
    pass


def pad_polygon(p: pa.Pad) -> list[tuple[float, float]]:
    a = math.radians(p.angle_deg)
    c, s = math.cos(a), math.sin(a)
    w, h = p.sx / 2, p.sy / 2
    return [(p.wx + x * c + y * s, p.wy - x * s + y * c) for x, y in ((-w, -h), (w, -h), (w, h), (-w, h))]


def physical_order(layers: list[str]) -> list[str]:
    inner = sorted((x for x in layers if x.startswith("In")), key=lambda q: int(re.sub(r"\D", "", q)))
    return [x for x in ("F.Cu",) if x in layers] + inner + [x for x in ("B.Cu",) if x in layers]


class Net:
    """Copper geometry of one net: polygons (mark 1 copper, 2 source, 3 sink), tracks, and barrels."""

    def __init__(self, board: pa.Board, net: str, a: list[str], b: list[str], min_width: float) -> None:
        self.layers = physical_order(board.copper_layers)
        ix = {n: i for i, n in enumerate(self.layers)}
        self.polys: list[tuple[int, int, list[tuple[float, float]]]] = []
        tracks = [(ix[s.layer], s.x1, s.y1, s.x2, s.y2, s.width) for s in board.segments if s.net == net and s.layer in ix]
        # Tracks thinner than the grid can resolve (sense stubs) are left out: this can only raise the result.
        self.segs = [s for s in tracks if s[5] >= min_width - 1e-9]
        self.thin = len(tracks) - len(self.segs)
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
                mark = 2 if names & set(a) else 3 if names & set(b) else 1
                found |= names & (set(a) | set(b))
                self.polys += [(mark, k, pad_polygon(p)) for k in lys]
                if len(lys) > 1:  # hole size is not in the parsed pad; 60% of the pad is a typical finished hole
                    self.vias.append((p.wx, p.wy, 0.6 * min(p.sx, p.sy), min(p.sx, p.sy), min(lys), max(lys)))
        if lost := (set(a) | set(b)) - found:
            raise Uncheckable(f"pin(s) not on net {net}: {', '.join(sorted(lost))}")


def solve(net: Net, h: float, thick: list[float], rho: float, plating: float, board_mm: float, max_cells: int):
    """Return (ohm, [(share, x, y)], (relative density per A, x, y, layer))."""
    xs = [x for _, _, q in net.polys for x, _ in q] + [s[i] + d * s[5] for s in net.segs for i in (1, 3) for d in (-1, 1)]
    ys = [y for _, _, q in net.polys for _, y in q] + [s[i] + d * s[5] for s in net.segs for i in (2, 4) for d in (-1, 1)]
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
        for j, cut in rows.items():
            cut.sort()
            base = (lyr * ny + j) * nx
            for a, b in zip(cut[::2], cut[1::2]):
                for i in range(base + max(0, math.ceil((a - x0) / h - 0.5)), base + math.ceil((b - x0) / h - 0.5)):
                    if mark > m[i]:
                        m[i] = mark
    for lyr, ax, ay, bx, by, w in net.segs:
        r = w / 2
        for j in range(int((min(ay, by) - r - y0) / h), int((max(ay, by) + r - y0) / h) + 1):
            for i in range(int((min(ax, bx) - r - x0) / h), int((max(ax, bx) + r - x0) / h) + 1):
                if pa._pt_seg_dist(x0 + (i + 0.5) * h, y0 + (j + 0.5) * h, ax, ay, bx, by)[0] <= r:
                    z = (lyr * ny + j) * nx + i
                    m[z] = m[z] or 1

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
    sheet = [t / rho for t in thick]

    def around(z: int) -> list[tuple[int, float]]:
        g = sheet[z // pl]
        out = [(q, g) for q in (z - 1, z + 1, z - nx, z + nx) if 0 <= q < len(m) and m[q]]
        return out + links[z] if z in links else out

    stack = [z for z in range(len(m)) if m[z] == 2]
    seen = set(stack)
    while stack:
        for q, _ in around(stack.pop()):
            if q not in seen:
                seen.add(q)
                stack.append(q)
    if not any(m[z] == 3 for z in seen):
        return None
    free = [z for z in sorted(seen) if m[z] == 1]
    if len(free) > max_cells:
        raise Uncheckable(f"{len(free)} cells at {h:g} mm grid (> {max_cells}); raise --grid-mm or --max-cells")
    pos = {z: i for i, z in enumerate(free)}
    n = len(free)
    diag, rhs, nbr = [0.0] * n, [0.0] * n, []
    for k, z in enumerate(free):
        row = []
        for q, g in around(z):
            diag[k] += g
            if m[q] == 1:
                row.append((pos[q], g))
            elif m[q] == 2:
                rhs[k] += g
        nbr.append(row)
    u, r = [0.0] * n, rhs[:]
    p = [a / b for a, b in zip(r, diag)]
    rz = first = sum(a * a / b for a, b in zip(r, diag))
    for _ in range(20000):
        if rz <= first * 1e-14:
            break
        ap = [diag[i] * p[i] - sum(g * p[q] for q, g in nbr[i]) for i in range(n)]
        al = rz / sum(a * b for a, b in zip(p, ap))
        u = [a + al * b for a, b in zip(u, p)]
        r = [a - al * b for a, b in zip(r, ap)]
        nxt = sum(a * a / b for a, b in zip(r, diag))
        p = [a / b + nxt / rz * c for a, b, c in zip(r, diag, p)]
        rz = nxt
    else:
        raise Uncheckable("solver did not converge")
    volt = lambda z: 1.0 if m[z] == 2 else 0.0 if m[z] == 3 else u[pos[z]]
    amps = sum(g * (1.0 - volt(q)) for z in seen if m[z] == 2 for q, g in around(z) if m[q] != 2)
    share: dict[tuple[int, int], float] = defaultdict(float)
    for k, lyr, a, b, g in barrels:
        if a in seen and b in seen:
            share[k, lyr] += g * (volt(a) - volt(b)) / amps
    top = max(((abs(c), net.vias[k][0], net.vias[k][1]) for (k, _), c in share.items()), default=(0.0, 0.0, 0.0))

    def flow(z: int) -> tuple[float, float]:
        g, v = sheet[z // pl], volt(z)
        f = [g * (v - volt(q)) if m[q] and q in seen else 0.0 for q in (z + 1, z - 1, z + nx, z - nx)]
        return (f[0] - f[1]) / 2 / amps / h, (f[2] - f[3]) / 2 / amps / h

    vec = {z: flow(z) for z in free}
    w = max(1, round(0.25 / h))
    peak = (0.0, 0.0, 0.0, 0)
    for z in free:
        near = [vec[q] for dj in range(-w, w + 1) for di in range(-w, w + 1) if (q := z + di + dj * nx) in vec]
        dens = math.hypot(sum(a for a, _ in near), sum(b for _, b in near)) / len(near) / (thick[z // pl] / OZ_MM)
        if dens > peak[0]:
            peak = (dens, x0 + (z % pl % nx + 0.5) * h, y0 + (z % pl // nx + 0.5) * h, z // pl)
    return 1.0 / amps, top, peak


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
            net = Net(board, name, a, b, 1.5 * args.grid_mm)
            if any(z.net == name and not z.polygons for z in board.zones):
                raise Uncheckable(f"unfilled zone on {name}: refill zones first")
            thick = [OZ_MM * (args.outer_oz if x in ("F.Cu", "B.Cu") else args.inner_oz) for x in net.layers]
            runs = [solve(net, g, thick, rho, args.plating_um / 1000, args.board_mm, args.max_cells) for g in (args.grid_mm, 1.5 * args.grid_mm)]
        except (KeyError, TypeError, ValueError, Uncheckable) as exc:
            print(f"UNCHECKABLE {rule.get('net') if isinstance(rule, dict) else rule}: {exc!r}" if isinstance(exc, (KeyError, TypeError)) else f"UNCHECKABLE {rule.get('net')}: {exc}")
            missing += 1
            continue
        if runs[0] is None and net.thin:
            print(f"UNCHECKABLE {name}: path needs {net.thin} track(s) thinner than {1.5 * args.grid_mm:g} mm; lower --grid-mm")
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
        if net.thin:
            print(f"NOTE {name}: {net.thin} track(s) thinner than {1.5 * args.grid_mm:g} mm ignored (conservative)")
        if band > 15:
            print(f"NOTE {name}: grid spread {band:.0f}% -> rerun with a smaller --grid-mm before relying on this number")
    print(f"COPPER SOLVER (experimental): {len(rules)} rules | {bad} violations | {missing} uncheckable")
    return 1 if bad else (2 if missing else 0)


if __name__ == "__main__":
    raise SystemExit(main())
