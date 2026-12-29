#!/usr/bin/env python3
"""Audit released Gerber X2 + Excellon files for defects DRC does not report (stdlib only).

Usage: gerber_audit.py open-vias <gerber_dir|gerbers.zip> [--max-solder-ratio 0.25] [--filled-capped]

open-vias: finds small drilled holes that are NOT covered by solder mask inside a soldered (pasted) pad.
Such holes wick solder away during reflow. Volume ratio = drilled barrel volume / reflowed solder volume
(an upper bound: a tented far side traps gas and slows wicking, but adds voiding risk).
Exit codes: 0 clean | 1 violation | 2 uncheckable (missing layer, unsupported Gerber feature).
"""
from __future__ import annotations

import argparse
import ast
import math
import operator
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

Pt = tuple[float, float]
Poly = list[Pt]


class Uncheckable(Exception):
    pass


def circle(x: float, y: float, r: float, n: int = 32) -> Poly:
    return [(x + r * math.cos(2 * math.pi * k / n), y + r * math.sin(2 * math.pi * k / n)) for k in range(n)]


def convex_hull(pts: list[Pt]) -> Poly:
    p = sorted(set(pts))

    def half(seq: list[Pt]) -> Poly:
        h: Poly = []
        for a in seq:
            while len(h) > 1 and (h[-1][0] - h[-2][0]) * (a[1] - h[-2][1]) - (h[-1][1] - h[-2][1]) * (a[0] - h[-2][0]) <= 0:
                h.pop()
            h.append(a)
        return h

    return half(p)[:-1] + half(p[::-1])[:-1] if len(p) > 2 else p


def contains(poly: Poly, x: float, y: float) -> bool:
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        (ax, ay), (bx, by) = poly[i], poly[j]
        if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
            inside = not inside
        j = i
    return inside


def edge_distance(poly: Poly, x: float, y: float) -> float:
    best = math.inf
    for i in range(len(poly)):
        (ax, ay), (bx, by) = poly[i - 1], poly[i]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / l2)) if l2 else 0.0
        best = min(best, math.hypot(ax + t * dx - x, ay + t * dy - y))
    return best


def area(poly: Poly) -> float:
    return abs(sum(poly[i - 1][0] * poly[i][1] - poly[i][0] * poly[i - 1][1] for i in range(len(poly)))) / 2


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def macro_value(expr: str, params: list[float]) -> float:
    """Evaluate a Gerber macro expression ($n, + - x /) without eval()."""
    s = re.sub(r"\$(\d+)", lambda m: f"({params[int(m[1]) - 1] if int(m[1]) <= len(params) else 0.0})", expr)
    s = s.replace("x", "*").replace("X", "*").strip()

    def walk(n: ast.AST) -> float:
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return float(n.value)
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd)):
            return -walk(n.operand) if isinstance(n.op, ast.USub) else walk(n.operand)
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](walk(n.left), walk(n.right))
        raise Uncheckable(f"unsupported macro expression: {expr}")

    try:
        return walk(ast.parse(s, mode="eval").body)
    except (SyntaxError, ZeroDivisionError) as exc:
        raise Uncheckable(f"bad macro expression: {expr}") from exc


def aperture_shape(kind: str, p: list[float], macros: dict[str, list[str]]) -> list[Poly]:
    if kind == "C":
        return [circle(0, 0, p[0] / 2)]
    if kind == "R":
        w, h = p[0] / 2, p[1] / 2
        return [[(-w, -h), (w, -h), (w, h), (-w, h)]]
    if kind == "O":
        w, h = p[0] / 2, p[1] / 2
        r = min(w, h)
        return [convex_hull([q for s in (-1, 1) for q in circle(s * (w - r), s * (h - r), r)])]
    if kind not in macros:
        raise Uncheckable(f"unsupported aperture type: {kind}")
    if kind == "RoundRect" and len(p) >= 9:  # KiCad macro: hull of four corner circles (exact, avoids overlap)
        return [convex_hull([q for i in range(1, 9, 2) for q in circle(p[i], p[i + 1], p[0])])]
    out: list[Poly] = []
    for prim in macros[kind]:
        prim = prim.strip()
        if not prim or prim.startswith("0"):
            continue
        a = [macro_value(z, p) for z in prim.split(",")]
        code = int(a[0])
        if code != 1 and len(a) > 1 and a[1] == 0:
            raise Uncheckable("macro primitive with exposure off")
        if code == 1:
            if a[1] == 0:
                raise Uncheckable("macro primitive with exposure off")
            pts, rot = circle(a[3], a[4], a[2] / 2), a[5] if len(a) > 5 else 0.0
        elif code == 4:
            n = int(a[2])
            pts, rot = [(a[3 + 2 * i], a[4 + 2 * i]) for i in range(n)], a[5 + 2 * n] if len(a) > 5 + 2 * n else 0.0
        elif code == 20:
            (x1, y1, x2, y2), hw = a[3:7], a[2] / 2
            ln = math.hypot(x2 - x1, y2 - y1) or 1.0
            nx, ny = -(y2 - y1) / ln * hw, (x2 - x1) / ln * hw
            pts, rot = [(x1 + nx, y1 + ny), (x2 + nx, y2 + ny), (x2 - nx, y2 - ny), (x1 - nx, y1 - ny)], a[7] if len(a) > 7 else 0.0
        elif code == 21:
            w, h, cx, cy = a[2] / 2, a[3] / 2, a[4], a[5]
            pts, rot = [(cx - w, cy - h), (cx + w, cy - h), (cx + w, cy + h), (cx - w, cy + h)], a[6] if len(a) > 6 else 0.0
        else:
            raise Uncheckable(f"unsupported macro primitive {code}")
        c, s = math.cos(math.radians(rot)), math.sin(math.radians(rot))
        out.append([(x * c - y * s, x * s + y * c) for x, y in pts])
    return out


class Shape:
    __slots__ = ("ref", "pin", "polys", "box")

    def __init__(self, ref: str, pin: str, polys: list[Poly]) -> None:
        self.ref, self.pin, self.polys = ref, pin, polys
        xs = [x for p in polys for x, _ in p]
        ys = [y for p in polys for _, y in p]
        self.box = (min(xs), min(ys), max(xs), max(ys))

    def hit(self, x: float, y: float, r: float = 0.0) -> str | None:
        b = self.box
        if not (b[0] - r <= x <= b[2] + r and b[1] - r <= y <= b[3] + r):
            return None
        if any(contains(p, x, y) for p in self.polys):
            return "center"
        return "edge" if r and any(edge_distance(p, x, y) < r for p in self.polys) else None


def _arc(p0: Pt, p1: Pt, i: float, j: float, cw: bool) -> Poly:
    cx, cy = p0[0] + i, p0[1] + j
    r = math.hypot(i, j)
    a0, a1 = math.atan2(p0[1] - cy, p0[0] - cx), math.atan2(p1[1] - cy, p1[0] - cx)
    if cw and a1 >= a0:
        a1 -= 2 * math.pi
    if not cw and a1 <= a0:
        a1 += 2 * math.pi
    n = max(2, int(abs(a1 - a0) / math.radians(10)))
    return [(cx + r * math.cos(a0 + (a1 - a0) * k / n), cy + r * math.sin(a0 + (a1 - a0) * k / n)) for k in range(1, n + 1)]


def parse_gerber(text: str, names_only: bool = False) -> list[Shape]:
    """Return flashed, drawn, and region shapes in mm. names_only keeps component pads and ignores polarity."""
    fs = re.search(r"%FS[LT]AX\d(\d)Y\d\d\*%", text)
    if not fs:
        raise Uncheckable("missing %FS coordinate format")
    if "%FST" in text:
        raise Uncheckable("trailing-zero-suppressed coordinates")
    unit = 25.4 if "%MOIN*%" in text else 1.0
    scale = unit / 10 ** int(fs[1])
    if "%LPC*%" in text and not names_only:
        raise Uncheckable("clear-polarity (LPC) objects on a mask/paste layer")
    macros = {m[1]: m[2].replace("\n", "").replace("\r", "").split("*")[:-1] for m in re.finditer(r"%AM([^*]+)\*(.*?)%", text, re.S)}
    body = re.sub(r"%AM.*?%", "", text, flags=re.S)
    aps: dict[str, tuple[str, list[float], list[Poly]]] = {}
    out: list[Shape] = []
    ref = pin = ""
    ap = ""
    x = y = 0.0
    mode = "01"
    region: Poly | None = None
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("%ADD"):
            m = re.match(r"%ADD(\d+)([A-Za-z_.$][\w.$]*),?([-+\d.eEX]*)\*%", line)
            if not m:
                raise Uncheckable(f"bad aperture: {line[:40]}")
            p = [float(z) for z in m[3].split("X") if z]
            aps[m[1]] = (m[2], p, [[(u * unit, v * unit) for u, v in poly] for poly in aperture_shape(m[2], p, macros)])
        elif line.startswith("%TO.P,"):
            parts = line[6:].split("*")[0].split(",")
            ref, pin = parts[0], parts[1] if len(parts) > 1 else ""
        elif line.startswith("%TD"):
            if line in ("%TD*%", "%TD.P*%"):
                ref = pin = ""
        elif line.startswith("G36"):
            region = []
        elif line.startswith("G37"):
            if region and len(region) > 2:
                out.append(Shape(ref, pin, [region]))
            region = None
        elif re.fullmatch(r"(?:G54)?D[1-9]\d+\*", line):
            ap = re.sub(r"^G54", "", line)[1:-1]
        else:
            g = re.match(r"G0?([123])(?!\d)", line)
            if g:
                mode = "0" + g[1]
            m = re.match(r"(?:G0?[123])?(?:X([-+]?\d+))?(?:Y([-+]?\d+))?(?:I([-+]?\d+))?(?:J([-+]?\d+))?D0?([123])\*", line)
            if not m:
                continue
            nx = int(m[1]) * scale if m[1] else x
            ny = int(m[2]) * scale if m[2] else y
            i, j = (int(m[3]) * scale if m[3] else 0.0), (int(m[4]) * scale if m[4] else 0.0)
            op = m[5]
            step = _arc((x, y), (nx, ny), i, j, mode == "02") if op == "1" and mode != "01" else [(nx, ny)]
            if region is not None:
                if op == "2":
                    if len(region) > 2:
                        out.append(Shape(ref, pin, [region]))
                    region = [(nx, ny)]
                else:
                    region.extend(step)
            elif op == "3":
                if ap not in aps:
                    raise Uncheckable(f"flash with undefined aperture D{ap}")
                out.append(Shape(ref, pin, [[(nx + u, ny + v) for u, v in poly] for poly in aps[ap][2]]))
            elif op == "1" and not names_only:
                kind, p, _ = aps.get(ap, ("", [], []))
                if kind != "C":
                    raise Uncheckable("draw with a non-circular aperture on a mask/paste layer")
                if p[0] > 0:
                    prev = (x, y)
                    for q in step:
                        out.append(Shape(ref, pin, [convex_hull(circle(*prev, p[0] * unit / 2) + circle(*q, p[0] * unit / 2))]))
                        prev = q
            x, y = nx, ny
    return out


def parse_drill(text: str) -> list[tuple[float, float, float]]:
    unit = 25.4 if re.search(r"^INCH", text, re.M) else 1.0
    if unit == 1.0 and not re.search(r"^METRIC", text, re.M):
        raise Uncheckable("drill file does not declare METRIC or INCH")
    tools: dict[str, float] = {}
    cur = ""
    out = []
    for line in text.splitlines():
        if m := re.match(r"T0*(\d+)(?:[FS][\d.]+)*C([\d.]+)", line):
            tools[m[1]] = float(m[2]) * unit
        elif m := re.fullmatch(r"T0*(\d+)\s*", line):
            cur = m[1]
        elif m := re.match(r"X([-+]?[\d.]+)Y([-+]?[\d.]+)", line):
            if "." not in m[1] + m[2]:
                raise Uncheckable("drill coordinates without decimal points (zero suppression unknown)")
            if cur not in tools:
                raise Uncheckable("drill hit before tool selection")
            out.append((float(m[1]) * unit, float(m[2]) * unit, tools[cur]))
    return out


def load_package(src: Path) -> dict[str, list[str]]:
    """Classify files by X2 FileFunction first, then by common file-name conventions."""
    if src.is_dir():
        files = {p.name: p.read_text(encoding="utf-8", errors="replace") for p in sorted(src.rglob("*")) if p.is_file()}
    elif zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as z:
            files = {n: z.read(n).decode("utf-8", errors="replace") for n in sorted(z.namelist()) if not n.endswith("/")}
    else:
        raise Uncheckable(f"not a directory or zip: {src}")
    rules = [
        ("mask_top", r"Soldermask,Top", r"(F[._]Mask|\.gts$)"), ("mask_bot", r"Soldermask,Bot", r"(B[._]Mask|\.gbs$)"),
        ("paste_top", r"Paste,Top", r"(F[._]Paste|\.gtp$)"), ("paste_bot", r"Paste,Bot", r"(B[._]Paste|\.gbp$)"),
        ("cu_top", r"Copper,L\d+,Top", r"(F[._]Cu|\.gtl$)"), ("cu_bot", r"Copper,L\d+,Bot", r"(B[._]Cu|\.gbl$)"),
        ("npth", r"NonPlated", r"NPTH"), ("drill", r"(Plated|MixedPlating)", r"\.(drl|xln|exc)$"),
    ]
    out: dict[str, list[str]] = defaultdict(list)
    for name, text in files.items():
        fn = re.search(r"TF\.FileFunction,([^*\n]+)", text[:6000])
        for key, attr, pattern in rules:
            if (fn and re.match(attr, fn[1])) or (not fn and re.search(pattern, name, re.I)):
                out[key].append(text)
                break
    return out


def cmd_open_vias(args: argparse.Namespace) -> int:
    pkg = load_package(Path(args.package))
    if not pkg["drill"]:
        raise Uncheckable("no plated drill file found")
    holes = [h for t in pkg["drill"] for h in parse_drill(t) if h[2] <= args.max_drill_mm]
    if not pkg["mask_top"] and not pkg["mask_bot"]:
        raise Uncheckable("no solder mask layer found")
    if not pkg["paste_top"] and not pkg["paste_bot"]:
        raise Uncheckable("no paste layer found (include F.Paste/B.Paste to tell soldered pads apart)")
    pads: dict[tuple[str, str, str], dict] = {}
    unsoldered = 0
    for side in ("top", "bot"):
        mask = [s for t in pkg[f"mask_{side}"] for s in parse_gerber(t)]
        paste = [s for t in pkg[f"paste_{side}"] for s in parse_gerber(t)]
        copper = [s for t in pkg[f"cu_{side}"] for s in parse_gerber(t, names_only=True) if s.ref]
        for x, y, d in holes:
            hits = [(h, s) for s in mask if (h := s.hit(x, y, d / 2))]
            if not hits:
                continue
            # A via may have its own small opening on top of the pad opening: the largest one holds the solder.
            how = "center" if any(h == "center" for h, _ in hits) else "edge"
            opening = max((s for h, s in hits if h == how), key=lambda s: sum(area(p) for p in s.polys))
            cx, cy = (opening.box[0] + opening.box[2]) / 2, (opening.box[1] + opening.box[3]) / 2
            pad = next((c for c in copper if c.hit(x, y)), None) or next((c for c in copper if c.hit(cx, cy)), None)
            zone = pad or opening
            solder = [s for s in paste if zone.hit((s.box[0] + s.box[2]) / 2, (s.box[1] + s.box[3]) / 2)]
            if not pad and len(solder) > 1:
                # No pad names and a shared (gang) opening: only the paste nearest to the hole can feed it.
                solder = [min(solder, key=lambda s: 0.0 if s.hit(x, y) else min(edge_distance(p, x, y) for p in s.polys))]
                cx, cy = (solder[0].box[0] + solder[0].box[2]) / 2, (solder[0].box[1] + solder[0].box[3]) / 2
            if not solder:
                unsoldered += 1
                continue
            key = (side, pad.ref if pad else "?", pad.pin if pad else f"{cx:.2f},{cy:.2f}")
            rec = pads.setdefault(key, {"center": 0, "edge": 0, "hole": 0.0, "solder": sum(area(p) for s in solder for p in s.polys) * args.stencil_mm * args.metal_fraction})
            rec[how] += 1
            rec["hole"] += math.pi * d * d / 4 * args.board_mm
    bad = 0
    grazed = []
    for (side, ref, pin), r in sorted(pads.items(), key=lambda q: -q[1]["hole"] / q[1]["solder"]):
        if not r["center"]:
            grazed.append(f"{ref}.{pin}")
            continue
        ratio = r["hole"] / r["solder"]
        over = ratio > args.max_solder_ratio and not args.filled_capped
        bad += over
        if over and (args.all or bad <= 20):
            print(f"VIOLATION {ref}.{pin} ({side}): {r['center']} open + {r['edge']} edge-touching via(s) | hole/solder volume {ratio:.2f} > {args.max_solder_ratio:g}")
    if bad > 20 and not args.all:
        print(f"... {bad - 20} more pads (use --all)")
    if grazed and not args.filled_capped:
        print(f"REVIEW {len(grazed)} pad(s) only touched by a hole edge: {', '.join(grazed[:12])}{' ...' if len(grazed) > 12 else ''}")
    c, e = sum(r["center"] for r in pads.values()), sum(r["edge"] for r in pads.values())
    if args.filled_capped and pads:
        print("NOTE: --filled-capped set: requires written fab confirmation of IPC-4761 Type VII for these holes ('plugged' is not enough).")
    print(f"OPEN VIAS: {len(holes)} holes <= {args.max_drill_mm:g} mm | {c} open + {e} edge-touching in {len(pads)} soldered pads | {unsoldered} in unsoldered openings | violations: {bad}")
    return 1 if bad else 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("open-vias", help="Unmasked small holes inside soldered pads.")
    p.add_argument("package", help="Released Gerber directory or zip (mask, paste, outer copper, drill)")
    p.add_argument("--max-drill-mm", type=float, default=0.5, help="Largest hole treated as a via (default 0.5)")
    p.add_argument("--stencil-mm", type=float, default=0.12, help="Stencil thickness (default 0.12)")
    p.add_argument("--metal-fraction", type=float, default=0.5, help="Solder volume left after flux burns off (default 0.5)")
    p.add_argument("--board-mm", type=float, default=1.6, help="Board thickness (default 1.6)")
    p.add_argument("--max-solder-ratio", type=float, default=0.25, help="Allowed hole/solder volume ratio per pad (default 0.25)")
    p.add_argument("--filled-capped", action="store_true", help="Holes are ordered as IPC-4761 Type VII")
    p.add_argument("--all", action="store_true", help="List every pad")
    p.set_defaults(func=cmd_open_vias)
    args = ap.parse_args()
    if min(getattr(args, k) for k in ("max_drill_mm", "stencil_mm", "metal_fraction", "board_mm", "max_solder_ratio")) <= 0:
        print("UNCHECKABLE: numeric options must be > 0", file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except (Uncheckable, OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"UNCHECKABLE: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
