#!/usr/bin/env python3
"""Zero-pcbnew streaming KiCad .kicad_pcb physics and geometry auditor.

Uses Python 3.10+ standard library only. Streams past large (zone ...) blocks so
13 MB+ boards scan in around one second.
Subcommands: proximity, mounting-holes, density, trace-drop, board-mate, assembly-limits, via-budget, esd-ground,
decoupling, noisy-plane, return-path, layout-diff, progress (how far an unfinished board is), parity (same connections as the schematic, whatever the nets are called), netlist (KiCad XML from the board file).
Exit codes: 0 clean | 1 violation | 2 uncheckable (missing pin, corrupt file, disconnected net).
"""
from __future__ import annotations

import argparse
import fnmatch
import heapq
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from netlist_rules import LIVE_NAME, SWITCH_NODE, part_kind, plain_name, plain_names, read_xml

COPPER_LAYERS_ORDER = ("F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "In5.Cu", "In6.Cu", "B.Cu")
SKIP_BBOX_RE = re.compile(r"^(H\d+|FID\d*|MH\d*|TP\d*)$", re.IGNORECASE)
SENSE_PIN_RE = re.compile(r"V?O?_?(SNS|SENSE)\w*|V?FB\d?|VOUT_?S\w*", re.I)
SUPPLY_NAME_RE = re.compile(r"V\+|\+VS|[ADP]?VDD\w*|[ADP]?VCC\w*|P?VIN\d?|VBAT\w?|VMOT|VM|VS\+?|VBUS|VSUP\w*", re.I)
READY_BOARD_RE = re.compile(r"WeAct|Mini ?Core|Blue ?Pill|Black ?Pill|NUCLEO|Feather|Teensy|dev(elopment)?[ -]?(board|kit)|breakout|RaspberryPi_Pico|Raspberry Pi Pico|Arduino[_ ](Nano|Uno|Mega|Micro)", re.I)  # plugged or soldered on as a whole
SWITCH_PIN_RE = re.compile(SWITCH_NODE.pattern, re.I)
SWITCH_END_RE = re.compile(r"D(RAIN)?[_\d]*|S(OURCE)?[_\d]*|L[12][AB]?", re.I)
PUMP_PIN_RE = re.compile(r"V?CP\d?|CP[HLNP]\d?|CP\d?[+-]|V?B(OO)?ST\d?|BOOST\d?|V?BST_(BK|[A-D1-4])|C?BOOT\d?", re.I)  # their capacitor goes to the supply or the switch node, not to ground


ROUND_BOARD_MM = 8.0  # radius above which an outline arc is a shape of its own


@dataclass
class Pad:
    ref: str
    num: str
    wx: float
    wy: float
    sx: float
    sy: float
    angle_deg: float
    layers: set[str]
    net: str
    attr: str
    pinfunction: str = ""
    pintype: str = ""
    outline: list[tuple[list[tuple[float, float]], float]] = field(default_factory=list)  # real copper: (points, rounding radius) per piece
    drill: float = 0.0
    drill_y: float = 0.0


@dataclass
class Footprint:
    ref: str
    lib_id: str
    layer: str
    fx: float
    fy: float
    deg: float
    pads: list[Pad] = field(default_factory=list)
    attrs: set[str] = field(default_factory=set)
    value: str = ""

    @property
    def letter(self) -> str:
        return part_kind(self.ref, self.value, self.lib_id, "", list({p.num: p.pinfunction for p in self.pads if p.num}.values()))


@dataclass
class Segment:
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    net: str


@dataclass
class Via:
    x: float
    y: float
    size: float
    drill: float
    layers: tuple[str, str]
    net: str


@dataclass
class ZonePour:
    layers: set[str]
    net: str
    polygons: list[tuple[str, list[tuple[float, float]]]]  # (layer, pts)


@dataclass
class Board:
    copper_layers: list[str]
    nets: dict[int, str]
    footprints: dict[str, Footprint]
    segments: list[Segment]
    vias: list[Via]
    edge_points: list[tuple[float, float]]
    bad_arcs: list[tuple[float, float, float]]  # (mid_x, mid_y, angle_deg)
    zones: list[ZonePour] = field(default_factory=list)
    copper_net_nodes: int = 0
    resolved_copper_nets: int = 0
    net_shorts: dict[str, str] = field(default_factory=dict)
    stackup: dict[str, float] = field(default_factory=dict)
    duplicate_refs: list[str] = field(default_factory=list)
    twins: dict[str, list[Footprint]] = field(default_factory=dict)  # further footprints with a reference that is already in use
    graphic_copper_count: int = 0


class QuotedStr(str):
    """Distinguishes quoted string net names (e.g. KiCad 10 (net "3")) from numeric net IDs."""
    pass


def _decode_pcb_net(raw: str) -> str:
    """Decode only KiCad's {slash} escape; preserve ~{HOLD} and IO_{3}."""
    return raw.replace("{slash}", "/")


def _raw_short_net(raw: str) -> str:
    """Extract unambiguous short name BEFORE decoding {slash}."""
    if not raw.startswith("/"):
        return _decode_pcb_net(raw)
    if m := re.search(r"/(Net-\(|unconnected-\()", raw):
        return _decode_pcb_net(raw[m.start() + 1:])
    return _decode_pcb_net(raw.rsplit("/", 1)[-1])


def _register_net(raw: str, net_shorts: dict[str, str]) -> str:
    dec = _decode_pcb_net(raw)
    if dec and dec not in net_shorts:
        net_shorts[dec] = _raw_short_net(raw)
    return dec


def _err(msg: str, rc: int = 2) -> int:
    print(f"UNCHECKABLE: {msg}", file=sys.stderr)
    return rc


def _tokenize_sexp(block: str) -> list[Any]:
    """Parse a single S-expression block into nested Python lists."""
    out: list[Any] = []
    stack: list[list[Any]] = [out]
    i = 0
    n = len(block)
    while i < n:
        c = block[i]
        if c.isspace():
            i += 1
            continue
        if c == "(":
            lst: list[Any] = []
            stack[-1].append(lst)
            stack.append(lst)
            i += 1
            continue
        if c == ")":
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue
        if c == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                ch = block[j]
                if ch == "\\" and j + 1 < n:
                    nxt = block[j + 1]
                    buf.append({"n": "\n", "t": "\t", "r": "\r"}.get(nxt, nxt))
                    j += 2
                    continue
                if ch == '"':
                    break
                buf.append(ch)
                j += 1
            stack[-1].append(QuotedStr("".join(buf)))
            i = j + 1
            continue
        j = i
        while j < n and not block[j].isspace() and block[j] not in "()":
            j += 1
        stack[-1].append(block[i:j])
        i = j
    return out[0] if out and isinstance(out[0], list) else []


def iter_top_blocks(text: str, wanted: set[str]) -> Iterator[tuple[str, str]]:
    """Stream only requested top-level blocks from the root (kicad_pcb ...)."""
    n = len(text)
    i = text.find("(")
    if i == -1:
        return
    i += 1
    while i < n and text[i].isspace():
        i += 1
    while i < n and not text[i].isspace() and text[i] not in "()":
        i += 1

    depth = 1
    in_str = False
    while i < n and depth >= 1:
        c = text[i]
        if in_str:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            i += 1
            continue
        if c == "(":
            if depth == 1:
                start = i
                j = i + 1
                while j < n and text[j].isspace():
                    j += 1
                k = j
                while k < n and not text[k].isspace() and text[k] not in "()":
                    k += 1
                tag = text[j:k]
                keep = tag in wanted
                d = 1
                p = k
                s_in = False
                while p < n and d > 0:
                    ch = text[p]
                    if s_in:
                        if ch == "\\" and p + 1 < n:
                            p += 2
                            continue
                        if ch == '"':
                            s_in = False
                        p += 1
                        continue
                    if ch == '"':
                        s_in = True
                    elif ch == "(":
                        d += 1
                    elif ch == ")":
                        d -= 1
                    p += 1
                if keep:
                    yield tag, text[start:p]
                i = p
                continue
            depth += 1
            i += 1
            continue
        if c == ")":
            depth -= 1
            i += 1
            continue
        i += 1


def _child(node: list[Any], tag: str) -> list[Any] | None:
    for el in node[1:]:
        if isinstance(el, list) and el and el[0] == tag:
            return el
    return None


def _children(node: list[Any], tag: str) -> list[list[Any]]:
    return [el for el in node[1:] if isinstance(el, list) and el and el[0] == tag]


def _f(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _expand_layers(raw_layers: list[str], copper_layers: list[str]) -> set[str]:
    out: set[str] = set()
    cu_set = set(copper_layers)
    for lyr in raw_layers:
        if lyr == "*.Cu":
            out.update(copper_layers)
        elif lyr == "F&B.Cu":
            out.update({"F.Cu", "B.Cu"} & cu_set)
        elif lyr.endswith(".Cu"):
            out.add(lyr)
    return out


def _arc_sweep_deg(
    s: tuple[float, float], m: tuple[float, float], e: tuple[float, float]
) -> float | None:
    """Compute arc sweep angle in degrees from (start, mid, end) points."""
    x1, y1 = s
    x2, y2 = m
    x3, y3 = e
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-9:
        return None
    s1 = x1 * x1 + y1 * y1
    s2 = x2 * x2 + y2 * y2
    s3 = x3 * x3 + y3 * y3
    cx = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    cy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d

    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    a3 = math.atan2(y3 - cy, x3 - cx)

    def ccw(fr: float, to: float) -> float:
        return (to - fr) % (2.0 * math.pi)

    if ccw(a1, a2) <= ccw(a1, a3):
        sweep = ccw(a1, a3)
    else:
        sweep = ccw(a3, a1)
    return math.degrees(sweep)


def _pad_world_xy(fx: float, fy: float, fp_deg: float, px: float, py: float) -> tuple[float, float]:
    """Verified KiCad 9 pad transform (identical for both F.Cu and B.Cu)."""
    a = math.radians(fp_deg)
    return (
        fx + px * math.cos(a) + py * math.sin(a),
        fy - px * math.sin(a) + py * math.cos(a),
    )


def _resolve_net_node(nn: list[Any] | None, nets: dict[int, str]) -> tuple[bool, str]:
    """Resolve KiCad 9 numeric (net 1) / (net 1 "VBUS") and KiCad 10 string (net "VBUS") or (net "3")."""
    if not nn or len(nn) < 2:
        return False, ""
    if len(nn) >= 3:
        return True, str(nn[2])
    raw = nn[1]
    if isinstance(raw, QuotedStr):
        return True, str(raw)
    tok = str(raw)
    if tok.lstrip("-").isdigit():
        return True, nets.get(int(tok), "")
    return True, tok


def _sample_circle(cx: float, cy: float, r: float, steps: int = 16) -> list[tuple[float, float]]:
    return [(cx + r * math.cos(2.0 * math.pi * i / steps), cy + r * math.sin(2.0 * math.pi * i / steps)) for i in range(steps)]


def _sample_curve(pts: list[tuple[float, float]], steps: int = 16) -> list[tuple[float, float]]:
    if len(pts) != 4:
        return pts
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = pts
    out: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        u = 1.0 - t
        out.append((
            u**3 * x0 + 3 * u**2 * t * x1 + 3 * u * t**2 * x2 + t**3 * x3,
            u**3 * y0 + 3 * u**2 * t * y1 + 3 * u * t**2 * y2 + t**3 * y3,
        ))
    return out


def _is_copper_layer(layer: str) -> bool:
    return layer in ("F.Cu", "B.Cu") or bool(re.fullmatch(r"In\d+\.Cu", layer))


def _sample_arc(
    ps: tuple[float, float],
    pm: tuple[float, float],
    pe: tuple[float, float],
    steps: int = 16,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Approximate a 3-point circular arc by line segments for clearance checks."""
    ax, ay = ps
    bx, by = pm
    cx, cy = pe
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [(ps, pe)]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    if r <= 0:
        return [(ps, pe)]
    a1 = math.atan2(ay - uy, ax - ux)
    a2 = math.atan2(by - uy, bx - ux)
    a3 = math.atan2(cy - uy, cx - ux)

    def _ccw(u: float, v: float) -> float:
        return (v - u) % (2.0 * math.pi)

    if _ccw(a1, a2) <= _ccw(a1, a3):
        sweep = _ccw(a1, a3)
    else:
        sweep = -_ccw(a3, a1)
    pts = [(ux + r * math.cos(a1 + sweep * i / steps), uy + r * math.sin(a1 + sweep * i / steps)) for i in range(steps + 1)]
    return [(pts[i], pts[i + 1]) for i in range(steps)]


def _point_in_poly(px: float, py: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-18) + xi):
            inside = not inside
        j = i
    return inside


def _extract_balanced(text: str, start: int) -> tuple[str, int]:
    depth = 0
    in_str = False
    esc = False
    n = len(text)
    for i in range(start, n):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[start : i + 1], i + 1
    return text[start:], n


def _parse_outer_zone(blk: str, nets: dict[int, str], outer: tuple[str, str]) -> tuple[ZonePour | None, bool, bool]:
    """Fast regex-based outer-layer zone parser to avoid tokenizing huge filled polygons."""
    hdr_end = blk.find("(filled_polygon")
    hdr = blk[:hdr_end] if hdr_end != -1 else blk
    # Skip keepout zones (rule areas)
    if "(keepout" in hdr:
        return None, False, False
    z_layers: set[str] = set()
    lm = re.search(r'\(layers\s+([^)]*)\)', hdr)
    if lm:
        for tok in re.findall(r'"([^"]+)"|(\S+)', lm.group(1)):
            name = tok[0] or tok[1]
            if name == "*.Cu":
                z_layers.update(outer)
            elif name == "F&B.Cu":
                z_layers.update({"F.Cu", "B.Cu"} & set(outer))
            elif name in outer:
                z_layers.add(name)
    lm1 = re.search(r'\(layer\s+(?:"([^"]+)"|(\S+))\)', hdr)
    if lm1 and not lm:
        name = lm1.group(1) or lm1.group(2)
        if name in outer:
            z_layers.add(name)
    if not z_layers:
        return None, False, False

    has_net = False
    net_name = ""
    nnm = re.search(r'\(net_name\s+"([^"]*)"\)', hdr)
    if nnm:
        has_net = True
        net_name = nnm.group(1)
    else:
        nm = re.search(r'\(net\s+(?:"([^"]*)"|(-?\d+))\)', hdr)
        if nm:
            has_net = True
            if nm.group(1) is not None:
                net_name = nm.group(1)
            elif nm.group(2) is not None:
                net_name = nets.get(int(nm.group(2)), "")

    polys: list[tuple[str, list[tuple[float, float]]]] = []
    pos = 0
    while True:
        idx = blk.find("(filled_polygon", pos)
        if idx == -1:
            break
        fp_blk, pos = _extract_balanced(blk, idx)
        plm = re.search(r'\(layer\s+(?:"([^"]+)"|(\S+))\)', fp_blk[:120])
        plyr = (plm.group(1) or plm.group(2)) if plm else next(iter(z_layers))
        if plyr not in outer:
            continue
        pts_idx = fp_blk.find("(pts")
        if pts_idx == -1:
            continue
        pts_blk, _ = _extract_balanced(fp_blk, pts_idx)
        pts = [(float(x), float(y)) for x, y in re.findall(r'\(xy\s+([-\d.eE+]+)\s+([-\d.eE+]+)\)', pts_blk)]
        if len(pts) >= 3:
            polys.append((plyr, pts))
    return ZonePour(layers=z_layers, net=net_name, polygons=polys), has_net, bool(net_name)


def _arc_radius(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    """Radius of the circle through three points; the middle one need not be half-way."""
    twice = abs((b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1]))
    if math.dist(a, c) < 0.05:  # a full circle drawn as one arc
        return math.dist(a, b) / 2
    return math.dist(a, b) * math.dist(b, c) * math.dist(c, a) / (2 * twice) if twice > 1e-12 else math.inf


def _collect_edge_graphic(
    tag: str,
    node: list[Any],
    edge_points: list[tuple[float, float]],
    bad_arcs: list[tuple[float, float, float]],
    xform: Any = None,
) -> int:
    """Append Edge.Cuts points for a graphic node; return 1 if drawn on a copper layer."""
    ln = _child(node, "layer")
    if not ln or len(ln) < 2:
        return 0
    lyr = str(ln[1])
    if _is_copper_layer(lyr):
        return 1
    if lyr != "Edge.Cuts":
        return 0
    tx = xform if xform is not None else (lambda x, y: (x, y))
    if tag in ("gr_line", "fp_line", "gr_rect", "fp_rect"):
        s, e = _child(node, "start"), _child(node, "end")
        if s and e and len(s) >= 3 and len(e) >= 3:
            edge_points.extend([tx(_f(s[1]), _f(s[2])), tx(_f(e[1]), _f(e[2]))])
    elif tag in ("gr_arc", "fp_arc"):
        s, m, e = _child(node, "start"), _child(node, "mid"), _child(node, "end")
        turn = _child(node, "angle")
        if s and e and not m and turn and len(s) >= 3 and len(e) >= 3:  # KiCad 5: centre, first point, and angle
            cx, cy, dx, dy = _f(s[1]), _f(s[2]), _f(e[1]) - _f(s[1]), _f(e[2]) - _f(s[2])
            at = lambda deg: ["", cx + dx * math.cos(math.radians(deg)) - dy * math.sin(math.radians(deg)), cy + dx * math.sin(math.radians(deg)) + dy * math.cos(math.radians(deg))]
            s, m, e = at(0), at(_f(turn[1]) / 2), at(_f(turn[1]))
        if s and m and e and len(s) >= 3 and len(m) >= 3 and len(e) >= 3:
            ps = tx(_f(s[1]), _f(s[2]))
            pm = tx(_f(m[1]), _f(m[2]))
            pe = tx(_f(e[1]), _f(e[2]))
            segs = _sample_arc(ps, pm, pe, steps=16)
            if segs:
                edge_points.append(segs[0][0])
                edge_points.extend(p2 for _, p2 in segs)
            sw = _arc_sweep_deg(ps, pm, pe)
            # A rounded corner that bulges out is small; the arc of a round board is as large as the board itself
            if sw is not None and sw > 185.0 and _arc_radius(ps, pm, pe) < ROUND_BOARD_MM:
                bad_arcs.append((pm[0], pm[1], sw))
    elif tag in ("gr_circle", "fp_circle"):
        c, e = _child(node, "center"), _child(node, "end")
        if c and e and len(c) >= 3 and len(e) >= 3:
            pc, pe = tx(_f(c[1]), _f(c[2])), tx(_f(e[1]), _f(e[2]))
            r = math.hypot(pe[0] - pc[0], pe[1] - pc[1])
            edge_points.extend(_sample_circle(pc[0], pc[1], r))
    elif tag in ("gr_poly", "fp_poly"):
        pts = _child(node, "pts")
        if pts:
            for xy in _children(pts, "xy"):
                if len(xy) >= 3:
                    edge_points.append(tx(_f(xy[1]), _f(xy[2])))
    elif tag in ("gr_curve", "fp_curve"):
        pts = _child(node, "pts")
        if pts:
            raw_pts = [tx(_f(xy[1]), _f(xy[2])) for xy in _children(pts, "xy") if len(xy) >= 3]
            edge_points.extend(_sample_curve(raw_pts))
    return 0


def _numbers_names(text: str) -> bool:
    """KiCad 10 and its test versions put the pad number behind the pin name; older files must keep a real IN_1."""
    m = re.search(r"\(version (\d+)\)", text[:300])
    return m is None or int(m[1]) >= 20250000


def load_board(path: Path, load_outer_zones: bool = False, all_zone_layers: bool = False) -> Board:
    text = path.read_text(encoding="utf-8")
    if "(kicad_pcb" not in text[:200]:
        raise ValueError(f"Does not appear to be a KiCad PCB file: {path}")
    numbered_names = _numbers_names(text)

    wanted = {"layers", "setup", "net", "footprint", "module", "segment", "arc", "via", "gr_line", "gr_arc", "gr_rect", "gr_poly", "gr_circle", "gr_curve"}
    if load_outer_zones or all_zone_layers:
        wanted.add("zone")
    copper_layers: list[str] = []
    stackup: dict[str, float] = {}
    nets: dict[int, str] = {}
    net_shorts: dict[str, str] = {}
    footprints: dict[str, Footprint] = {}
    twins: dict[str, list[Footprint]] = defaultdict(list)
    graphic_copper_count = 0
    segments: list[Segment] = []
    vias: list[Via] = []
    zones: list[ZonePour] = []
    edge_points: list[tuple[float, float]] = []
    bad_arcs: list[tuple[float, float, float]] = []
    copper_net_nodes = 0
    resolved_copper_nets = 0

    raw_fps: list[list[Any]] = []
    outer = ("F.Cu", "B.Cu")
    for tag, blk in iter_top_blocks(text, wanted):
        if tag == "zone":
            zone_layers = tuple(copper_layers) if all_zone_layers and copper_layers else outer
            zp, has_n, res_n = _parse_outer_zone(blk, nets, zone_layers)
            if zp is not None:
                raw_zn = zp.net
                zp.net = _register_net(raw_zn, net_shorts) if raw_zn else ""
                zones.append(zp)
                if has_n:
                    copper_net_nodes += 1
                if res_n:
                    resolved_copper_nets += 1
            continue
        node = _tokenize_sexp(blk)
        if not node:
            continue
        if tag == "layers":
            for el in node[1:]:
                if isinstance(el, list) and len(el) >= 3 and isinstance(el[1], str):
                    nm = el[1]
                    if _is_copper_layer(nm):
                        copper_layers.append(nm)
        elif tag == "setup":
            su = _child(node, "stackup")
            if su:
                for ly in _children(su, "layer"):
                    if len(ly) >= 2 and isinstance(ly[1], str) and _is_copper_layer(ly[1]):
                        th = _child(ly, "thickness")
                        if th and len(th) >= 2:
                            t_mm = _f(th[1], -1.0)
                            if t_mm > 0:
                                stackup[str(ly[1])] = t_mm
        elif tag == "net":
            if len(node) >= 3:
                try:
                    raw_nm = str(node[2])
                    nets[int(node[1])] = raw_nm
                    if raw_nm:
                        _register_net(raw_nm, net_shorts)
                except ValueError:
                    pass
        elif tag in ("footprint", "module"):  # KiCad 5 and older call it a module
            raw_fps.append(node)
        elif tag == "segment":
            sn, en, wn, ln, nn = (
                _child(node, "start"), _child(node, "end"),
                _child(node, "width"), _child(node, "layer"), _child(node, "net"),
            )
            if sn and en and wn and ln and len(sn) >= 3 and len(en) >= 3:
                has_n, raw_net = _resolve_net_node(nn, nets)
                net_name = _register_net(raw_net, net_shorts) if raw_net else ""
                if has_n:
                    copper_net_nodes += 1
                if net_name:
                    resolved_copper_nets += 1
                segments.append(Segment(
                    layer=str(ln[1]),
                    x1=_f(sn[1]), y1=_f(sn[2]),
                    x2=_f(en[1]), y2=_f(en[2]),
                    width=_f(wn[1]),
                    net=net_name,
                ))
        elif tag == "arc":
            sn, mn, en, wn, ln, nn = (
                _child(node, "start"), _child(node, "mid"), _child(node, "end"),
                _child(node, "width"), _child(node, "layer"), _child(node, "net"),
            )
            if sn and mn and en and wn and ln and len(sn) >= 3 and len(mn) >= 3 and len(en) >= 3:
                has_n, raw_net = _resolve_net_node(nn, nets)
                net_name = _register_net(raw_net, net_shorts) if raw_net else ""
                if has_n:
                    copper_net_nodes += 1
                if net_name:
                    resolved_copper_nets += 1
                w_val = _f(wn[1])
                lyr = str(ln[1])
                for p1, p2 in _sample_arc((_f(sn[1]), _f(sn[2])), (_f(mn[1]), _f(mn[2])), (_f(en[1]), _f(en[2]))):
                    segments.append(Segment(layer=lyr, x1=p1[0], y1=p1[1], x2=p2[0], y2=p2[1], width=w_val, net=net_name))
        elif tag == "via":
            an, sn, dn, ln, nn = (
                _child(node, "at"), _child(node, "size"),
                _child(node, "drill"), _child(node, "layers"), _child(node, "net"),
            )
            if an and sn and len(an) >= 3:
                has_n, raw_net = _resolve_net_node(nn, nets)
                net_name = _register_net(raw_net, net_shorts) if raw_net else ""
                if has_n:
                    copper_net_nodes += 1
                if net_name:
                    resolved_copper_nets += 1
                l_pair = (str(ln[1]), str(ln[2])) if ln and len(ln) >= 3 else ("F.Cu", "B.Cu")
                vias.append(Via(
                    x=_f(an[1]), y=_f(an[2]),
                    size=_f(sn[1]),
                    drill=_f(dn[1]) if dn else 0.0,
                    layers=l_pair,
                    net=net_name,
                ))
        elif tag in ("gr_line", "gr_arc", "gr_rect", "gr_poly", "gr_circle", "gr_curve"):
            graphic_copper_count += _collect_edge_graphic(tag, node, edge_points, bad_arcs)

    if not copper_layers:
        copper_layers = ["F.Cu", "B.Cu"]

    nets = {k: _register_net(v, net_shorts) if v else "" for k, v in nets.items()}

    for node in raw_fps:
        lib_id = str(node[1]) if len(node) >= 2 else ""
        ln = _child(node, "layer")
        an = _child(node, "at")
        if not an or len(an) < 3:
            continue
        fx, fy = _f(an[1]), _f(an[2])
        deg = _f(an[3]) if len(an) >= 4 else 0.0
        fp_layer = str(ln[1]) if ln and len(ln) >= 2 else "F.Cu"

        ref = ""
        for prop in _children(node, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2])
                break
        if not ref:
            for ft in _children(node, "fp_text"):
                if len(ft) >= 3 and str(ft[1]) == "reference":
                    ref = str(ft[2])
                    break
        if not ref:
            continue

        attr_n = _child(node, "attr")
        fp_attrs = {str(x) for x in attr_n[1:] if isinstance(x, str)} if attr_n else set()
        fp = Footprint(ref=ref, lib_id=lib_id, layer=fp_layer, fx=fx, fy=fy, deg=deg, attrs=fp_attrs, value=next((str(p[2]) for tag in ("property", "fp_text") for p in _children(node, tag) if len(p) > 2 and str(p[1]).lower() == "value"), ""))
        fp_xform = lambda x, y, _fx=fx, _fy=fy, _d=deg: _pad_world_xy(_fx, _fy, _d, x, y)
        for el in node[1:]:
            if isinstance(el, list) and el and el[0] in ("fp_line", "fp_arc", "fp_rect", "fp_poly", "fp_circle", "fp_curve"):
                graphic_copper_count += _collect_edge_graphic(el[0], el, edge_points, bad_arcs, xform=fp_xform)
        for pn in _children(node, "pad"):
            if len(pn) < 4:
                continue
            pnum = str(pn[1])
            pattr = str(pn[2])
            pan = _child(pn, "at")
            psn = _child(pn, "size")
            pln = _child(pn, "layers")
            pnet = _child(pn, "net")
            pdrill = _child(pn, "drill")
            pfunc_n = _child(pn, "pinfunction")
            pfunc = str(pfunc_n[1]) if pfunc_n and len(pfunc_n) >= 2 else ""
            ptype_n = _child(pn, "pintype")
            ptype = str(ptype_n[1]) if ptype_n and len(ptype_n) >= 2 else ""
            px = _f(pan[1]) if pan and len(pan) >= 3 else 0.0
            py = _f(pan[2]) if pan and len(pan) >= 3 else 0.0
            # KiCad stores absolute pad rotation and omits it when 0 degrees.
            pdeg = _f(pan[3]) if pan and len(pan) >= 4 else 0.0
            sx = _f(psn[1]) if psn and len(psn) >= 3 else 0.0
            sy = _f(psn[2]) if psn and len(psn) >= 3 else 0.0
            drill_x = drill_y = 0.0
            if pdrill and len(pdrill) >= 2:
                nums = [x for x in pdrill[1:] if isinstance(x, str) and x != "oval"]
                if str(pdrill[1]) == "oval" and len(nums) >= 2:
                    drill_x, drill_y = _f(nums[0]), _f(nums[1])
                elif nums:
                    drill_x = drill_y = _f(nums[0])
            raw_l = [str(x) for x in pln[1:]] if pln else []
            lset = _expand_layers(raw_l, copper_layers)
            has_n, raw_net = _resolve_net_node(pnet, nets)
            net_name = _register_net(raw_net, net_shorts) if raw_net else ""
            if has_n:
                copper_net_nodes += 1
            if net_name:
                resolved_copper_nets += 1
            wx, wy = _pad_world_xy(fx, fy, deg, px, py)
            outline = _pad_outline(pn, sx, sy, lambda x, y, c=math.cos(math.radians(pdeg)), s=math.sin(math.radians(pdeg)): (wx + x * c + y * s, wy - x * s + y * c))
            fp.pads.append(Pad(
                ref=ref, num=pnum, wx=wx, wy=wy, sx=sx, sy=sy,
                angle_deg=pdeg, layers=lset, net=net_name, attr=pattr, pinfunction=pfunc, pintype=ptype,
                outline=outline, drill=drill_x, drill_y=drill_y,
            ))
        pins = [(p.num, p.pinfunction) for p in fp.pads]
        for p, name in zip(fp.pads, plain_names(pins) if numbered_names else [plain_name(fn) for _, fn in pins]):
            p.pinfunction = name
        if ref in footprints:
            twins[ref].append(footprints[ref])
        footprints[ref] = fp

    return Board(
        copper_layers=copper_layers, nets=nets, footprints=footprints,
        segments=segments, vias=vias, edge_points=edge_points, bad_arcs=bad_arcs,
        zones=zones, copper_net_nodes=copper_net_nodes, resolved_copper_nets=resolved_copper_nets,
        net_shorts=net_shorts, stackup=stackup, duplicate_refs=list(twins), twins=dict(twins),
        graphic_copper_count=graphic_copper_count,
    )


def _pad_outline(pn: list[Any], sx: float, sy: float, world: Any) -> list[tuple[list[tuple[float, float]], float]]:
    """Copper of a pad as pieces of (points, radius): one point is a disc, two a capsule, more a polygon with rounded corners."""
    kind = str(pn[3]) if len(pn) > 3 and not isinstance(pn[3], list) else "rect"
    drill, options, prims, ratio = _child(pn, "drill"), _child(pn, "options"), _child(pn, "primitives"), _child(pn, "roundrect_rratio")
    off = _child(drill, "offset") if drill else None
    ox, oy = (_f(off[1]), _f(off[2])) if off and len(off) >= 3 else (0.0, 0.0)
    if kind == "custom":
        anchor = _child(options, "anchor") if options else None
        kind = str(anchor[1]) if anchor and len(anchor) > 1 else "circle"
    r = min(sx, sy) / 2 if kind in ("circle", "oval") else min(sx, sy) * (_f(ratio[1]) if ratio and kind == "roundrect" else 0.0)
    hx, hy = max(sx / 2 - r, 0.0), max(sy / 2 - r, 0.0)
    corners = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
    pieces = [(list(dict.fromkeys(corners)), r)]
    for g in (prims[1:] if prims else []):
        if not isinstance(g, list):
            continue
        half = _f((_child(g, "width") or [0, 0])[1]) / 2
        at = lambda tag: (_f(q[1]), _f(q[2])) if (q := _child(g, tag)) and len(q) >= 3 else None
        if g[0] == "gr_poly" and (pts := _child(g, "pts")):
            pieces.append(([(_f(q[1]), _f(q[2])) for q in _children(pts, "xy") if len(q) >= 3], half))
        elif g[0] == "gr_line" and at("start") and at("end"):
            pieces.append(([at("start"), at("end")], half))
        elif g[0] == "gr_circle" and at("center") and at("end"):
            pieces.append(([at("center")], math.dist(at("center"), at("end")) + half))
        elif g[0] == "gr_rect" and at("start") and at("end"):
            (x0, y0), (x1, y1) = at("start"), at("end")
            pieces.append(([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], half))
    return [([world(x + ox, y + oy) for x, y in pts], rad) for pts, rad in pieces if pts]


def _pt_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> tuple[float, float]:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 == 0.0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(x1 + t * dx - px, y1 + t * dy - py), t


def _pt_rot_rect_dist(px: float, py: float, pad: Pad) -> float:
    a = math.radians(pad.angle_deg)
    rx = px - pad.wx
    ry = py - pad.wy
    lx = rx * math.cos(a) - ry * math.sin(a)
    ly = rx * math.sin(a) + ry * math.cos(a)
    dx = max(abs(lx) - pad.sx * 0.5, 0.0)
    dy = max(abs(ly) - pad.sy * 0.5, 0.0)
    return math.hypot(dx, dy)


def _find_pads(board: Board, pin_spec: str) -> list[Pad]:
    if "." not in pin_spec:
        return []
    ref, pnum = pin_spec.split(".", 1)
    fp = board.footprints.get(ref)
    if not fp:
        return []
    return [p for p in fp.pads if p.num == pnum or (p.pinfunction and p.pinfunction == plain_name(pnum))]


def _is_foreign_net(net: str, hole_net: str) -> bool:
    if not net or net.startswith("unconnected-"):
        return False
    return net != hole_net


def cmd_proximity(args: argparse.Namespace) -> int:
    pcb_p, rules_p = Path(args.board), Path(args.rules)
    if not pcb_p.is_file() or not rules_p.is_file():
        return _err("PCB or rules JSON file not found.")
    try:
        board = load_board(pcb_p)
        raw = json.loads(rules_p.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return _err(str(exc))

    rules = raw.get("rules") if isinstance(raw, dict) else raw
    if not isinstance(rules, list) or not rules:
        return _err("Rules list is empty or malformed.")

    fails = 0
    missing = 0
    for idx, r in enumerate(rules, 1):
        if not isinstance(r, dict) or "a" not in r or "b" not in r or "max_mm" not in r:
            print(f"MISSING rule #{idx}: 'a', 'b', 'max_mm' are required")
            missing += 1
            continue
        pa = _find_pads(board, str(r["a"]))
        pb = _find_pads(board, str(r["b"]))
        if not pa or not pb:
            which = str(r["a"]) if not pa else str(r["b"])
            print(f"MISSING pin not found: {which}")
            missing += 1
            continue
        max_mm = _f(r["max_mm"], -1.0)
        if max_mm < 0.0:
            print(f"MISSING invalid max_mm: {r['max_mm']!r}")
            missing += 1
            continue
        dist = min(math.hypot(a.wx - b.wx, a.wy - b.wy) for a in pa for b in pb)
        reason = str(r.get("reason", ""))
        if dist > max_mm:
            fails += 1
            print(f"VIOLATION {r['a']} <-> {r['b']}: {dist:.2f} mm > {max_mm:.2f} mm | {reason}")

    print(f"PROXIMITY: {len(rules)} rules | {fails} violations | {missing} uncheckable")
    return 1 if fails else (2 if missing else 0)


WASHER_OD = {2.0: 5.0, 2.5: 6.0, 3.0: 7.0, 4.0: 9.0, 5.0: 10.0, 6.0: 12.0, 8.0: 16.0}  # ISO 7089, mm


def _washer_radius(hole: Footprint) -> float:
    """Radius under a plain washer plus 0.5 mm for play, from the screw size in the footprint name; 5 mm (M4) when it does not tell."""
    if m := re.search(r"(?<![A-Za-z0-9])M(\d(?:\.\d)?)(?![\d.]*mm)", hole.lib_id):
        size = float(m[1])
    elif m := re.search(r"(\d+(?:\.\d+)?)mm", hole.lib_id):
        size = max((k for k in WASHER_OD if k < float(m[1])), default=2.0)
    else:
        return 5.0
    return WASHER_OD[min(WASHER_OD, key=lambda k: abs(k - size))] / 2.0 + 0.5


def cmd_mounting_holes(args: argparse.Namespace) -> int:
    pcb_p = Path(args.board)
    if not pcb_p.is_file():
        return _err(f"PCB not found: {pcb_p}")
    if args.radius_mm is not None and args.radius_mm <= 0:
        return _err("--radius-mm must be > 0.")
    try:
        board = load_board(pcb_p, load_outer_zones=True)
    except (OSError, UnicodeError, ValueError) as exc:
        return _err(str(exc))

    if board.copper_net_nodes > 0 and board.resolved_copper_nets == 0:
        return _err("Copper net nodes exist, but zero net names could be resolved (check KiCad format).")

    unfilled = [z.net or "(unnamed)" for z in board.zones if z.net and not z.polygons]
    if unfilled:
        return _err(
            f"Unfilled outer-layer zone(s) found ({', '.join(sorted(set(unfilled))[:5])}) -- "
            "refill zones in KiCad before running mounting-holes."
        )

    pref = re.escape(args.hole_prefix)
    hole_re = re.compile(rf"^{pref}\d+$", re.IGNORECASE)
    holes: list[Footprint] = [
        fp for fp in sorted(board.footprints.values(), key=lambda f: f.ref)
        if hole_re.match(fp.ref) or "mountinghole" in fp.lib_id.lower()
    ]
    if not holes:
        if args.allow_no_holes:
            print("WARNING: No mounting holes found (--allow-no-holes).")
            return 0
        return _err("No mounting holes found (pass --allow-no-holes if intentional).")

    outer = ("F.Cu", "B.Cu")
    violations: dict[tuple[str, str, str], float] = {}
    keep: dict[str, float] = {}

    for h in holes:
        hx, hy = h.fx, h.fy
        radius = keep[h.ref] = args.radius_mm if args.radius_mm is not None else _washer_radius(h)
        hole_net = next((p.net for p in h.pads if p.net), "")
        for s in board.segments:
            if s.layer not in outer or not _is_foreign_net(s.net, hole_net):
                continue
            d, _ = _pt_seg_dist(hx, hy, s.x1, s.y1, s.x2, s.y2)
            clearance = d - s.width * 0.5
            if clearance < radius:
                key = (h.ref, s.layer, s.net)
                violations[key] = min(violations.get(key, 1e9), max(0.0, clearance))
        for v in board.vias:
            if not _is_foreign_net(v.net, hole_net):
                continue
            clearance = math.hypot(hx - v.x, hy - v.y) - v.size * 0.5
            if clearance < radius:
                for lyr in outer:
                    key = (h.ref, lyr, v.net)
                    violations[key] = min(violations.get(key, 1e9), max(0.0, clearance))
        for fp in board.footprints.values():
            if fp.ref == h.ref:
                continue
            for p in fp.pads:
                if p.attr == "np_thru_hole" or not _is_foreign_net(p.net, hole_net):
                    continue
                hit_outer = [lyr for lyr in outer if lyr in p.layers]
                if not hit_outer:
                    continue
                clearance = _pt_rot_rect_dist(hx, hy, p)
                if clearance < radius:
                    for lyr in hit_outer:
                        key = (h.ref, lyr, p.net)
                        violations[key] = min(violations.get(key, 1e9), max(0.0, clearance))
        for z in board.zones:
            if not _is_foreign_net(z.net, hole_net):
                continue
            for lyr, poly in z.polygons:
                if lyr not in outer:
                    continue
                if _point_in_poly(hx, hy, poly):
                    clearance = 0.0
                else:
                    clearance = 1e9
                    n_pts = len(poly)
                    for idx in range(n_pts):
                        p1 = poly[idx]
                        p2 = poly[(idx + 1) % n_pts]
                        d, _ = _pt_seg_dist(hx, hy, p1[0], p1[1], p2[0], p2[1])
                        if d < clearance:
                            clearance = d
                if clearance < radius:
                    key = (h.ref, lyr, z.net)
                    violations[key] = min(violations.get(key, 1e9), max(0.0, clearance))

    near = 0
    for (href, lyr, net), mm_val in sorted(violations.items()):
        side = "top" if lyr == "F.Cu" else "bottom"
        if args.radius_mm is None and (mm_val >= keep[href] - 0.5 or _is_ground(net, board)):  # play of the screw, or ground under the head
            near += 1
            print(f"REVIEW {href} {side} {net} {mm_val:.2f} mm " + ("lies under the washer: fine only if the screw may be grounded" if mm_val < keep[href] - 0.5 else "is beside the washer, which can sit 0.5 mm off centre"))
            continue
        print(f"UNDER-WASHER {href} {side} {net} {mm_val:.2f} mm (< {keep[href]:.2f} mm)")
    radii = "/".join(f"{r:.2f}" for r in sorted(set(keep.values())))
    print(f"MOUNTING HOLES: {len(holes)} holes | radius {radii} mm | copper violations: {len(violations) - near}")
    return 1 if len(violations) > near else 0


def cmd_density(args: argparse.Namespace) -> int:
    pcb_p = Path(args.board)
    if not pcb_p.is_file():
        return _err(f"PCB not found: {pcb_p}")
    if args.grid_mm <= 0 or args.max_cell_pct <= 0:
        return _err("--grid-mm and --max-cell-pct must be > 0.")
    try:
        board = load_board(pcb_p)
    except (OSError, UnicodeError, ValueError) as exc:
        return _err(str(exc))

    if not board.edge_points:
        return _err("No Edge.Cuts outline found.")
    xs = [p[0] for p in board.edge_points]
    ys = [p[1] for p in board.edge_points]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return _err("Invalid Edge.Cuts bounding box.")

    for mx, my, sw in board.bad_arcs:
        print(f"INVERTED ARC WARNING ({mx:.2f}, {my:.2f}): sweep angle {sw:.1f} deg (> 185 deg) -- check inner corner!")

    outside: list[str] = []
    g = args.grid_mm
    nx = max(1, math.ceil(w / g))
    ny = max(1, math.ceil(h / g))
    pad_area = [[0.0] * nx for _ in range(ny)]
    part_cnt = [[0] * nx for _ in range(ny)]
    thirds = [0, 0, 0]

    for fp in sorted(board.footprints.values(), key=lambda f: f.ref):
        if SKIP_BBOX_RE.match(fp.ref) or "mountinghole" in fp.lib_id.lower() or "fiducial" in fp.lib_id.lower():
            continue
        if not any(x0 - 0.05 <= x <= x1 + 0.05 and y0 - 0.05 <= y <= y1 + 0.05 for x, y in [(p.wx, p.wy) for p in fp.pads] or [(fp.fx, fp.fy)]):  # a battery holder may hang over the edge
            outside.append(f"{fp.ref} ({fp.fx:.2f}, {fp.fy:.2f})")
            continue
        ci = min(nx - 1, max(0, int((fp.fx - x0) / g)))
        cj = min(ny - 1, max(0, int((fp.fy - y0) / g)))
        part_cnt[cj][ci] += 1
        t_idx = min(2, max(0, int((fp.fx - x0) / w * 3.0)))
        thirds[t_idx] += 1
        for p in fp.pads:
            pi = min(nx - 1, max(0, int((p.wx - x0) / g)))
            pj = min(ny - 1, max(0, int((p.wy - y0) / g)))
            pad_area[pj][pi] += max(0.25, p.sx * p.sy)

    hot_cells: list[tuple[int, int, float]] = []
    cell_a = g * g
    for j in range(ny):
        for i in range(nx):
            pct = 100.0 * pad_area[j][i] / cell_a
            if pct > args.max_cell_pct:
                hot_cells.append((i, j, pct))

    print(f"DENSITY: board {w:.1f}x{h:.1f} mm | {sum(thirds)} parts | L/C/R: {thirds[0]}/{thirds[1]}/{thirds[2]}")
    print(
        f"  Grid {g:g} mm ({nx}x{ny}) | >{args.max_cell_pct:g}% dense cells: {len(hot_cells)} | "
        f"inverted arcs: {len(board.bad_arcs)} | out-of-board: {len(outside)}"
    )
    for msg in outside[:20]:
        print(f"  OUT-OF-BOARD: {msg}")
    for i, j, pct in sorted(hot_cells, key=lambda q: -q[2])[:8]:
        print(f"  DENSE CELL ({x0 + i*g:.1f}, {y0 + j*g:.1f}): {pct:.0f}% ({part_cnt[j][i]} parts)")

    fail = bool(outside or board.bad_arcs or (args.strict and hot_cells))
    if not fail and not any(fp.pads for fp in board.footprints.values()):
        return _err("No footprint with pads on the board; only the outline was checked.")
    return 1 if fail else 0


def _via_layer_set(via: Via, copper_layers: list[str]) -> list[str]:
    l0, l1 = via.layers
    if l0 in copper_layers and l1 in copper_layers:
        i0, i1 = copper_layers.index(l0), copper_layers.index(l1)
        lo, hi = min(i0, i1), max(i0, i1)
        return copper_layers[lo : hi + 1]
    return list(copper_layers)


def _solve_net_path(
    board: Board,
    net: str,
    pin_a: str,
    pin_b: str,
    rho_ohm_mm: float,
    t_outer_mm: float,
    t_inner_mm: float,
    via_ohm: float,
) -> tuple[float, float, float, int, bool] | None:
    pads_a = [p for p in _find_pads(board, pin_a) if p.net == net]
    pads_b = [p for p in _find_pads(board, pin_b) if p.net == net]
    if not pads_a or not pads_b:
        return None

    G: dict[Any, list[tuple[Any, float, float, float, int, bool]]] = defaultdict(list)

    def add_edge(u: Any, v: Any, r: float, w: float, ln: float, dv: int, inner: bool = False) -> None:
        G[u].append((v, r, w, ln, dv, inner))
        G[v].append((u, r, w, ln, dv, inner))

    def nk(layer: str, x: float, y: float) -> tuple[str, float, float]:
        return (layer, round(x, 2), round(y, 2))

    nodes: list[tuple[str, float, float]] = []
    segs = [s for s in board.segments if s.net == net]
    for s in segs:
        if s.width <= 0:
            continue
        ln = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
        if ln == 0.0:
            continue
        is_inner = s.layer not in ("F.Cu", "B.Cu")
        t_mm = t_inner_mm if is_inner else t_outer_mm
        u = nk(s.layer, s.x1, s.y1)
        v = nk(s.layer, s.x2, s.y2)
        add_edge(u, v, rho_ohm_mm * ln / (s.width * t_mm), s.width, ln, 0, is_inner)
        nodes.extend([u, v])

    vias = [v for v in board.vias if v.net == net]
    for via in vias:
        ls = _via_layer_set(via, board.copper_layers)
        if len(ls) >= 2:
            base = nk(ls[0], via.x, via.y)
            nodes.append(base)
            for lyr in ls[1:]:
                nxt = nk(lyr, via.x, via.y)
                add_edge(base, nxt, via_ohm, 99.0, 0.0, 1)
                nodes.append(nxt)

    uniq_nodes = list(set(nodes))
    by_layer: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
    for nd in uniq_nodes:
        by_layer[nd[0]].append(nd)

    for s in segs:
        if s.width <= 0:
            continue
        ln_tot = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
        if ln_tot == 0.0:
            continue
        is_inner = s.layer not in ("F.Cu", "B.Cu")
        t_mm = t_inner_mm if is_inner else t_outer_mm
        for nd in by_layer.get(s.layer, ()):
            _, nx, ny = nd
            d, t = _pt_seg_dist(nx, ny, s.x1, s.y1, s.x2, s.y2)
            if 0.001 < t < 0.999 and d < 0.025:
                for ex, ey in ((s.x1, s.y1), (s.x2, s.y2)):
                    el_len = math.hypot(nx - ex, ny - ey)
                    if el_len > 0.0:
                        add_edge(nd, nk(s.layer, ex, ey), rho_ohm_mm * el_len / (s.width * t_mm), s.width, el_len, 0, is_inner)

    # Connect pads to any matching copper node inside pad box (+0.025 mm tolerance) using 1e-7 ohm link.
    all_net_pads = [p for fp in board.footprints.values() for p in fp.pads if p.net == net]
    for p in all_net_pads:
        pnode = ("PAD", p.ref, p.num, round(p.wx, 3), round(p.wy, 3))
        for lyr in p.layers:
            for nd in by_layer.get(lyr, ()):
                if _pt_rot_rect_dist(nd[1], nd[2], p) <= 0.025:
                    add_edge(pnode, nd, 1e-7, 99.0, 0.0, 0)

    starts = [("PAD", p.ref, p.num, round(p.wx, 3), round(p.wy, 3)) for p in pads_a]
    goals = {("PAD", p.ref, p.num, round(p.wx, 3), round(p.wy, 3)) for p in pads_b}
    pq: list[tuple[float, int, Any, float, float, int, bool]] = []
    seq = 0
    for st in starts:
        seq += 1
        heapq.heappush(pq, (0.0, seq, st, 99.0, 0.0, 0, False))
    seen: set[Any] = set()
    while pq:
        r_acc, _, u, min_w, l_acc, v_acc, used_in = heapq.heappop(pq)
        if u in goals:
            return r_acc, (0.0 if min_w > 90 else min_w), l_acc, v_acc, used_in
        if u in seen:
            continue
        seen.add(u)
        for v, dr, w, dl, dv, is_in in G.get(u, ()):
            if v not in seen:
                seq += 1
                heapq.heappush(pq, (r_acc + dr, seq, v, min(min_w, w), l_acc + dl, v_acc + dv, used_in or is_in))
    return None


def cmd_trace_drop(args: argparse.Namespace) -> int:
    pcb_p, rules_p = Path(args.board), Path(args.rules)
    if not pcb_p.is_file() or not rules_p.is_file():
        return _err("PCB or rules JSON file not found.")
    if args.oz <= 0 or (args.inner_oz is not None and args.inner_oz <= 0) or args.temp_c < -273.15 or args.via_mohm < 0:
        return _err("oz > 0, inner-oz > 0, temp_c >= -273.15, and via_mohm >= 0 are required.")
    try:
        board = load_board(pcb_p, all_zone_layers=True)
        raw = json.loads(rules_p.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return _err(str(exc))
    pour_nets = {z.net for z in board.zones if z.polygons}
    if board.copper_net_nodes > 0 and board.resolved_copper_nets == 0:
        return _err("Copper net nodes exist, but zero net names could be resolved (check KiCad format).")
    rules = raw.get("rules") if isinstance(raw, dict) else raw
    if not isinstance(rules, list) or not rules:
        return _err("Rules list is empty or malformed.")

    rho = 1.724e-5 * (1.0 + 0.00393 * (args.temp_c - 20.0))  # ohm*mm
    t_outer_mm = args.oz * 0.0348
    t_inner_mm = (args.inner_oz if args.inner_oz is not None else args.oz) * 0.0348
    via_ohm = args.via_mohm / 1000.0
    warned_inner = False

    fails = 0
    missing = 0
    for idx, r in enumerate(rules, 1):
        try:
            net = str(r["net"])
            pa, pb = str(r["a"]), str(r["b"])
            cur = _f(r["current_a"])
            max_drop = _f(r["max_drop_mv"])
            min_w_req = _f(r.get("min_width_mm", 0.0))
        except (KeyError, TypeError):
            print(f"MISSING rule #{idx}: net, a, b, current_a, max_drop_mv are required")
            missing += 1
            continue
        res = _solve_net_path(board, net, pa, pb, rho, t_outer_mm, t_inner_mm, via_ohm)
        if res is None:
            if net in pour_nets:
                print(f"UNCHECKABLE {net} {pa} -> {pb}: no trace-only path; this net has a copper pour, which trace-drop does not model -> use copper_solver.py")
            else:
                print(f"OPEN/MISSING {net} {pa} -> {pb}: no continuous copper path found")
            missing += 1
            continue
        r_ohm, min_w, length_mm, n_via, used_inner = res
        if used_inner and args.inner_oz is None and not warned_inner:
            print("NOTE: --inner-oz not set; assuming inner copper equals --oz (many fabs default to 0.5 oz).")
            warned_inner = True
        r_mohm = r_ohm * 1000.0
        drop_mv = cur * r_mohm
        bad = drop_mv > max_drop or (min_w_req > 0 and min_w < min_w_req)
        if bad:
            fails += 1
        tag = "VIOLATION" if bad else "OK"
        print(
            f"{tag} {net} {pa}->{pb} | L={length_mm:.2f} mm | minW={min_w:.2f} mm | "
            f"R={r_mohm:.2f} mOhm | dV={drop_mv:.2f} mV (max {max_drop:.2f}) | via={n_via}"
        )

    print(f"TRACE DROP: {len(rules)} rules | {fails} violations | {missing} uncheckable")
    return 1 if fails else (2 if missing else 0)


def cmd_board_mate(args: argparse.Namespace) -> int:
    main_p, child_p = Path(args.main), Path(args.daughter)
    if not main_p.is_file() or not child_p.is_file():
        return _err("Main or daughterboard PCB file not found.")
    if args.tol_mm < 0:
        return _err("--tol-mm must be >= 0.")
    pairs: list[tuple[str, str]] = []
    for tok in args.pairs.split(","):
        if ":" not in tok:
            return _err(f"Invalid --pairs entry (expected MAIN_REF:DAUGHTER_REF): {tok}")
        a, b = tok.split(":", 1)
        pairs.append((a.strip(), b.strip()))
    if not pairs:
        return _err("At least one connector pair is required.")

    try:
        main_b = load_board(main_p)
        child_b = load_board(child_p)
    except (OSError, UnicodeError, ValueError) as exc:
        return _err(str(exc))

    fails = 0
    missing = 0
    checked = 0
    for ra, rb in pairs:
        fa, fb = main_b.footprints.get(ra), child_b.footprints.get(rb)
        if not fa or not fb:
            print(f"MISSING connector not found: {ra if not fa else rb}")
            missing += 1
            continue
        pa = {p.num: p for p in fa.pads if p.num}
        pb = {p.num: p for p in fb.pads if p.num}
        nums = sorted(set(pa) | set(pb))
        if not nums:
            print(f"MISSING {ra}:{rb} has no numbered pads")
            missing += 1
            continue
        for num in nums:
            if num not in pa or num not in pb:
                print(f"MISSING pin {ra}.{num} <-> {rb}.{num}")
                missing += 1
                continue
            checked += 1
            ax, ay = pa[num].wx, pa[num].wy
            ex, ey = pb[num].wx + args.dx, pb[num].wy + args.dy
            diff = math.hypot(ax - ex, ay - ey)
            if diff > args.tol_mm:
                fails += 1
                print(
                    f"VIOLATION {ra}.{num} ({ax:.2f},{ay:.2f}) != "
                    f"{rb}.{num}+{args.dx:g},{args.dy:g} ({ex:.2f},{ey:.2f}) | delta {diff:.3f} mm"
                )

    print(f"BOARD MATE: {checked} pins | {fails} mismatch | {missing} missing")
    return 1 if fails else (2 if missing else 0)


GROUND_RE = re.compile(r"(?!.*(?:FLT|FAULT|SENSE|DET|OK$|LOSS))(?:(?:[ADPS]|(?:ISO|SEC|PRI|HV|LV|MCU|USB|CAN|ANA|DIG|PWR|SIG|CHASSIS|ANALOG|DIGITAL|POWER|BAT|BATT|MOT|MOTOR|BUS|LOGIC|RS\d+|\d+V\d?)_)?GND(?:A|D|PWR|REF|S)?|VSSA?)(?:$|[_\d])", re.I)


def _short(net: str, board: Board | None = None) -> str:
    if board is not None and net in board.net_shorts:
        return board.net_shorts[net]
    if not net.startswith("/"):
        return net
    if m := re.search(r"/(Net-\(|unconnected-\()", net):
        return net[m.start() + 1:]
    return net.rsplit("/", 1)[-1]


def _is_ground(net: str, board: Board | None = None) -> bool:
    return bool(GROUND_RE.match(_short(net, board)))


def _in_poly(pts: list[tuple[float, float]], x: float, y: float) -> bool:
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        (ax, ay), (bx, by) = pts[i], pts[j]
        if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
            inside = not inside
        j = i
    return inside


def _load_checked(raw_path: str, need_nets: bool = True, **kw: bool) -> Board | str:
    p = Path(raw_path)
    if not p.is_file():
        return f"PCB file not found: {raw_path}"
    try:
        board = load_board(p, **kw)
    except (OSError, UnicodeError, ValueError) as exc:
        return str(exc)
    if need_nets and board.copper_net_nodes > 0 and board.resolved_copper_nets == 0:
        return "Copper net nodes exist, but zero net names could be resolved (check KiCad format)."
    return board


def cmd_assembly_limits(args: argparse.Namespace) -> int:
    """Board size, handling rail, fiducials, and break-line MLCC distance vs. the chosen assembler's limits."""
    board = _load_checked(args.board, need_nets=False)
    if isinstance(board, str):
        return _err(board)
    if len(board.edge_points) < 2:
        return _err("No Edge.Cuts outline found.")
    x0, x1 = min(p[0] for p in board.edge_points), max(p[0] for p in board.edge_points)
    y0, y1 = min(p[1] for p in board.edge_points), max(p[1] for p in board.edge_points)
    w, h = x1 - x0, y1 - y0
    bad: list[str] = []
    if args.min_board:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)", args.min_board)
        if not m:
            return _err("--min-board must look like 70x70 (mm).")
        lo, hi = sorted((float(m[1]), float(m[2])))
        if min(w, h) < lo or max(w, h) < hi:
            bad.append(f"BOARD SIZE {w:.1f}x{h:.1f} mm is below the assembler minimum {args.min_board} mm -> panelize or enlarge")

    # Rails normally sit on two opposite edges; report each edge pair separately and pass if either pair is free.
    fids = [f for f in board.footprints.values() if f.ref.upper().startswith("FID") or "fiducial" in f.lib_id.lower()]
    pads = [(f.ref, p) for f in board.footprints.values() for p in f.pads if f not in fids and not f.ref.startswith(args.hole_prefix)]
    near = {"left/right": set(), "top/bottom": set()}
    for ref, p in pads:
        a = math.radians(p.angle_deg)
        hx = (abs(p.sx * math.cos(a)) + abs(p.sy * math.sin(a))) / 2
        hy = (abs(p.sx * math.sin(a)) + abs(p.sy * math.cos(a))) / 2
        if min(p.wx - x0, x1 - p.wx) - hx < args.rail_mm:
            near["left/right"].add(ref)
        if min(p.wy - y0, y1 - p.wy) - hy < args.rail_mm:
            near["top/bottom"].add(ref)
    if all(near.values()):
        txt = "; ".join(f"{k}: {len(v)} part(s) {', '.join(sorted(v)[:4])}" for k, v in near.items())
        bad.append(f"RAIL no opposite edge pair is clear by {args.rail_mm:g} mm ({txt}) -> add break-away rails")
    edge = lambda x, y: min(x - x0, x1 - x, y - y0, y1 - y)
    if len(fids) < args.min_fiducials:
        bad.append(f"FIDUCIAL {len(fids)} found, {args.min_fiducials} required (on board or rail)")
    for f in fids:
        if edge(f.fx, f.fy) < args.fiducial_edge_mm:
            bad.append(f"FIDUCIAL {f.ref} is {edge(f.fx, f.fy):.2f} mm from the edge (< {args.fiducial_edge_mm:g} mm)")
    for ln in bad:
        print("VIOLATION " + ln)
    big = sorted(
        (edge(f.fx, f.fy), f.ref) for f in board.footprints.values()
        if f.letter == "C" and re.search(r"_(0805|1206|1210|1812|2220)_", f.lib_id) and edge(f.fx, f.fy) < args.mlcc_edge_mm
    )
    if big:
        print(f"REVIEW MLCC within {args.mlcc_edge_mm:g} mm of an edge (cracks if that edge is a break line): " + ", ".join(f"{r} {d:.1f}" for d, r in big[:10]))
    print(f"ASSEMBLY LIMITS: board {w:.1f}x{h:.1f} mm | {len(fids)} fiducials | violations: {len(bad)}")
    return 1 if bad else 0


def cmd_via_budget(args: argparse.Namespace) -> int:
    """Count layer changes per signal net; autorouters with a cheap via cost scatter them over critical nets."""
    board = _load_checked(args.board, all_zone_layers=True)
    if isinstance(board, str):
        return _err(board)
    try:
        crit = re.compile(args.critical, re.I)
    except re.error as exc:
        return _err(f"Bad --critical regex: {exc}")
    poured = {z.net for z in board.zones}
    count: dict[str, int] = defaultdict(int)
    length: dict[str, float] = defaultdict(float)
    for v in board.vias:
        count[v.net] += 1
    for s in board.segments:
        length[s.net] += math.hypot(s.x2 - s.x1, s.y2 - s.y1)
    # Poured nets and rails may use many vias on purpose, but a net named critical is never exempt.
    rail = re.compile(r"\+|V(?:CC|DD|BUS|BAT|IN|OUT|SYS|M)(?:$|[_\d])", re.I)
    every = [n for n in set(count) | set(length) if n and not _is_ground(n, board)]
    critical = [n for n in every if crit.search(_short(n, board))]
    nets = [n for n in every if n in critical or (n not in poured and not rail.match(_short(n, board)))]
    if not critical:
        return _err(f"No net matches --critical {args.critical!r}; name the board's safety/fault nets.")
    bad = 0
    for n in sorted(nets, key=lambda q: -count[q]):
        limit = args.max_critical if n in critical else args.max_other
        if count[n] > limit:
            bad += 1
            print(f"VIOLATION {_short(n, board)}: {count[n]} vias over {length[n]:.0f} mm (> {limit}{', critical net' if n in critical else ''})")
    print(f"VIA BUDGET: {len(nets)} signal nets ({len(critical)} critical) | violations: {bad}")
    return 1 if bad else 0


def cmd_esd_ground(args: argparse.Namespace) -> int:
    """Every surge/ESD clamp needs several ground vias close to its ground pad."""
    board = _load_checked(args.board)
    if isinstance(board, str):
        return _err(board)
    refs = [r.strip() for r in args.refs.split(",") if r.strip()]
    if not refs:
        return _err("--refs is empty; name the board's clamps.")
    gv = [v for v in board.vias if _is_ground(v.net, board)]
    bad = missing = 0
    for ref in refs:
        fp = board.footprints.get(ref)
        if fp and "dnp" in fp.attrs:
            print(f"MISSING {ref}: marked DNP on board")
            missing += 1
            continue
        gnd = [p for p in fp.pads if _is_ground(p.net, board)] if fp else []
        if not gnd:
            print(f"MISSING {ref}: " + ("no ground pad" if fp else "not found on board"))
            missing += 1
            continue
        if any(len([x for x in p.layers if x.endswith(".Cu")]) > 1 for p in gnd):
            continue  # through-hole ground pin already reaches the planes
        n = sum(any(v.net == p.net and _pt_rot_rect_dist(v.x, v.y, p) <= args.radius_mm for p in gnd) for v in gv)
        if n < args.min_vias:
            bad += 1
            print(f"VIOLATION {ref}: {n} ground via(s) within {args.radius_mm:g} mm of its ground pad (< {args.min_vias})")
    print(f"ESD GROUND: {len(refs)} clamps | violations: {bad} | uncheckable: {missing} | proximity on the same net only: confirm wide copper from pad to vias")
    return 1 if bad else (2 if missing else 0)


def _crystal_gaps(board: Board) -> list[tuple[float, str, str, str]]:
    """(distance, crystal, net, chip) for the two pins of a crystal and the chip that both of them reach, also through one series resistor."""
    at: dict[str, list[Pad]] = defaultdict(list)
    for f in board.footprints.values():
        for p in f.pads:
            if p.net and "dnp" not in f.attrs:
                at[p.net].append(p)

    def signal(n: str) -> bool:
        """No ground and no supply: not by its name, by a supply pin on it, or by a capacitor far too large for a crystal."""
        if not n or _is_ground(n, board) or LIVE_NAME.match(_short(n, board)) or re.match(r"(?:\w*_)?[ADP]?V(?:DD|CC|OSC|IO|REF|OUT)", _short(n, board), re.I):
            return False
        return not any(SUPPLY_NAME_RE.fullmatch(p.pinfunction) or p.pintype.startswith("power") or board.footprints[p.ref].letter == "C" and re.search(r"\d\s*[nuµμ]|^0?\.\d+$", board.footprints[p.ref].value, re.I) for p in at[n])

    rows = []
    for f in board.footprints.values():
        text = f"{f.value} {f.lib_id}"
        named = re.search(r"crystal|xtal|quartz|\d\s*[kM]Hz|HC-?49", text, re.I)
        ends = {p.net: p for p in f.pads if p.net and not _is_ground(p.net, board)}
        if "dnp" in f.attrs or not (f.letter == "Y" or re.match(r"(X|XTAL)\d", f.ref) and named) or len(ends) != 2 or not all(signal(n) for n in ends):
            continue  # an oscillator with a supply pin drives its line: it may be anywhere
        if re.search(r"oscillator|\bosc\d*|[TV]C?XO|MEMS", text, re.I) or any(re.fullmatch(r"V\+|VDD|VCC|(CLK_?)?OUT(PUT)?|OE|EN|E/D|ST", p.pinfunction, re.I) for p in f.pads):
            continue
        reach: list[dict[str, float]] = []
        for net, p in ends.items():
            ways = {net} | {q.net for r in at[net] if board.footprints[r.ref].letter == "R" for q in board.footprints[r.ref].pads if signal(q.net) and q.net not in ends}
            near: dict[str, float] = {}
            for q in (q for n in ways for q in at[n] if board.footprints[q.ref].letter == "U"):
                near[q.ref] = min(near.get(q.ref, math.inf), max(0.0, math.dist((p.wx, p.wy), (q.wx, q.wy)) - min(p.sx, p.sy) / 2 - min(q.sx, q.sy) / 2))
            reach.append(near)
        chips = set(reach[0]) & set(reach[1])
        if chips:
            chip = min(chips, key=lambda c: reach[0][c] + reach[1][c])
            rows += [(near[chip], f.ref, net, chip) for net, near in zip(ends, reach)]
    return rows


def cmd_decoupling(args: argparse.Namespace) -> int:
    """List-free: every IC supply pin needs a capacitor to ground on the same net nearby."""
    board = _load_checked(args.board)
    if isinstance(board, str):
        return _err(board)
    caps: list[tuple[Pad, set[str]]] = []  # (pad, nets at the other end)
    for fp in board.footprints.values():
        if "dnp" not in fp.attrs and fp.letter == "C":
            caps += [(p, {q.net for q in fp.pads if q.net and q.net != p.net}) for p in fp.pads if p.net]
    types: dict[tuple[str, str], str] = {}
    about: dict[str, str] = {}
    if args.netlist:
        try:
            root = read_xml(args.netlist)
        except (OSError, ET.ParseError) as exc:
            return _err(f"Netlist: {exc}")
        types = {(d.get("ref", ""), d.get("pin", "")): d.get("pintype") or "" for d in root.iter("node")}
        named = {(d.get("ref", ""), d.get("pin", "")): d.get("pinfunction") or "" for d in root.iter("node")}
        for fp in board.footprints.values():
            for p in fp.pads:
                p.pinfunction = p.pinfunction or named.get((fp.ref, p.num), "")
        about = {c.get("ref", ""): (lib.get("description") or "") if (lib := c.find("libsource")) is not None else "" for c in root.iter("comp")}
    ties: dict[str, set[str]] = defaultdict(set)  # grounds joined by a net tie or a 0 ohm part
    for fp in board.footprints.values():
        ends = {p.net for p in fp.pads if p.net}
        if len(ends) == 2 and "dnp" not in fp.attrs and (fp.ref.startswith("NT") or fp.letter == "R" and re.fullmatch(r"0+(\.0+)?\s*(R|Ω|ohms?)?|0R0*", fp.value.strip(), re.I)):
            for n in ends:
                ties[n] |= ends
    checked = bad = 0
    for fp in sorted(board.footprints.values(), key=lambda f: f.ref):
        if "dnp" in fp.attrs or fp.letter != "U":
            continue
        pins: dict[str, list[Pad]] = defaultdict(list)
        kind = lambda p: types.get((fp.ref, p.num)) or p.pintype
        half_bridge = any(re.fullmatch(r"VB|HB|BOOT|HO|HG|GH", p.pinfunction, re.I) for p in fp.pads)  # there VS is the switch node: a capacitor to ground would be a fault
        grounds = {p.pinfunction.upper(): p.net for p in fp.pads if p.net and re.fullmatch(r"[ADP]?GND\w*|VSS\w?|V?IN-|RTN", p.pinfunction, re.I)}
        floating = {p.net for p in fp.pads if p.net and re.fullmatch(r"COM[AB12]?", p.pinfunction, re.I) and not LIVE_NAME.match(_short(p.net, board)) and (kind(p).startswith("power") or any(re.fullmatch(r"VEE[AB12]?", q.pinfunction, re.I) for q in fp.pads))}
        own = set(grounds.values()) | floating  # an isolated side has a ground of another name
        other = lambda p: any(rx.fullmatch(p.pinfunction) for rx in (PUMP_PIN_RE, SWITCH_PIN_RE, SENSE_PIN_RE)) or bool(SWITCH_END_RE.fullmatch(p.pinfunction or _short(p.net, board)))
        by_name = not any(kind(p).startswith("power_in") and p.net and p.net not in own and not _is_ground(p.net, board) and not other(p) for p in fp.pads)  # many makers deliver symbols whose pins are all "passive"
        for p in fp.pads:
            if (SUPPLY_NAME_RE.fullmatch(p.pinfunction) if by_name else kind(p).startswith("power_in")) and p.net and not _is_ground(p.net, board) and p.net not in own and not other(p) and not (half_bridge and p.pinfunction.upper() in ("VS", "VS1", "VS2", "VSA", "VSB")):
                pins[p.net].append(p)
        for net, pads in pins.items():
            checked += 1
            side = {n for p in pads for name, n in grounds.items() if re.search(r"\d$", name) and p.pinfunction[-1:] == name[-1]} if len(own) > 1 else set()  # VDD2 of an isolator belongs to GND2
            mine = [c for c, far in caps if c.net == net and any(n in side or bool(ties.get(n, set()) & side) if side else n in own or _is_ground(n, board) or any(m in own or _is_ground(m, board) for m in ties.get(n, ())) for n in far)]
            if READY_BOARD_RE.search(f"{fp.value} {fp.lib_id.split(':')[-1]}"):
                print(f"REVIEW {fp.ref} {_short(net, board)}: {fp.value} looks like a finished board with capacitors of its own, so their distance was not judged; a long supply line still wants one beside it")
                continue
            if not mine and net.startswith("unconnected-"):
                print(f"REVIEW {fp.ref}: supply pin {pads[0].num} ({pads[0].pinfunction or '?'}) is connected to nothing: right only if the datasheet allows it")
                continue
            if not mine and re.search(r"\bTVS\b|\bESD\b|USBLC|SRV05|TPD\dE|PRTR", f"{fp.value} {about.get(fp.ref, '')}", re.I):
                print(f"REVIEW {fp.ref} {_short(net, board)}: no capacitor to ground at the supply pin of this ESD array; most datasheets ask for 100 nF, so that a strike on a data line does not lift the supply")
                continue
            if not mine and re.search(r"surge|ideal diode|hot.?swap|reverse (supply|polarity|voltage)|\bUV/OV\b", about.get(fp.ref, ""), re.I):
                print(f"REVIEW {fp.ref} {_short(net, board)}: no capacitor to ground. Parts that stop surges and reversed supplies are often used without one: see its datasheet, and check the overshoot when the cable is plugged in")
                continue
            if not mine:
                bad += 1
                print(f"VIOLATION {fp.ref} {_short(net, board)}: no capacitor to ground on this net")
                continue
            far = []
            by_pin = defaultdict(list)
            for p in pads:
                by_pin[p.num].append(p)
            pads = [max(same, key=lambda p: p.sx * p.sy) for same in by_pin.values()]  # thermal vias in a pad are one pin
            for p in pads:  # judge every supply pin: one served pin must not hide the others
                gap, ref = min((max(0.0, min(_pt_rot_rect_dist(c.wx, c.wy, p) - min(c.sx, c.sy) / 2, _pt_rot_rect_dist(p.wx, p.wy, c) - min(p.sx, p.sy) / 2)), c.ref) for c in mine)
                if gap > args.max_mm:
                    far.append((gap, p.num, ref))
            if far:
                gap, pin, ref = max(far)
                clamp = bool(re.search(r"\bTVS\b|\bESD\b|USBLC|SRV05|TPD\dE|PRTR", f"{fp.value} {about.get(fp.ref, '')}", re.I))
                fast = len(own) > 1 or any(re.fullmatch(r"(BST|BOOT|VB|HB|HO|LO|HG|LG|GATE|OUT[HL]|DR[VN])_?\w?\d?", p.pinfunction, re.I) or SWITCH_PIN_RE.fullmatch(p.pinfunction) for p in fp.pads) or re.search(r"buck|boost|step-?(down|up)|switching|gate.?driver|isolat", about.get(fp.ref, ""), re.I)
                slow = clamp or gap <= (1.2 if fast else 1.5 if len({p.num for p in fp.pads if p.num}) >= 16 else 2) * args.max_mm  # an amplifier lives with more distance than a controller, a converter or an isolator with next to none
                bad += not slow
                print(f"{'REVIEW' if slow else 'VIOLATION'} {fp.ref} {_short(net, board)}: {len(far)} of {len(pads)} supply pin(s) too far, worst pin {pin}: nearest is {ref} at {gap:.1f} mm (> {args.max_mm:g} mm)")
    worst: dict[tuple[str, str], tuple[float, str]] = {}
    for gap, ref, net, chip in _crystal_gaps(board):
        worst[ref, chip] = max(worst.get((ref, chip), (0.0, "")), (gap, net))
    for (ref, chip), (gap, net) in sorted(worst.items()):
        if gap > args.crystal_mm:
            bad += gap > 2 * args.crystal_mm
            print(f"{'VIOLATION' if gap > 2 * args.crystal_mm else 'REVIEW'} {ref} {_short(net, board)}: the crystal is {gap:.1f} mm away from its pin at {chip} (> {args.crystal_mm:g} mm): long lines add capacitance and pick up noise, and the oscillator may not start")
    if not checked and board.footprints and not any(f.letter == "U" for f in board.footprints.values()):
        print("DECOUPLING: there is no chip (U, IC) on this board, so nothing needs a capacitor beside it")
        return 0
    if not checked:
        return _err("No IC pad has pin type 'power_in' (pass --netlist netlist.xml, or update the PCB from the schematic).")
    print(f"DECOUPLING: {checked} supply net(s) at ICs | violations: {bad} | straight-line distance only: check loop and vias by eye")
    return 1 if bad else 0


def cmd_progress(args: argparse.Namespace) -> int:
    """How far an unfinished board is, and what comes next."""
    board = _load_checked(args.board, need_nets=False, all_zone_layers=True)
    if isinstance(board, str):
        return _err(board)
    try:
        root = read_xml(args.netlist) if args.netlist else None
    except (OSError, ET.ParseError) as exc:
        return _err(f"Netlist: {exc}")
    flag = lambda c, name: any((p.get("name") or "").lower() == name for p in c.findall("property"))
    wanted = {c.get("ref", "") for c in root.iter("comp") if not flag(c, "exclude_from_board") and not flag(c, "dnp") and not SKIP_BBOX_RE.match(c.get("ref", ""))} if root is not None else set()
    real = {r: f for r, f in board.footprints.items() if f.pads and not SKIP_BBOX_RE.match(r) and "dnp" not in f.attrs}
    total = len(wanted | set(real))
    if not total:
        return _err("No part with pads on the board.")
    xs, ys = [p[0] for p in board.edge_points], [p[1] for p in board.edge_points]
    parked = sorted(r for r, f in real.items() if xs and not any(min(xs) <= p.wx <= max(xs) and min(ys) <= p.wy <= max(ys) for p in f.pads))
    lacking = sorted(wanted - set(board.footprints))
    placed = total - len(parked) - len(lacking)
    pads = Counter(net for f in real.values() for net in {p.net for p in f.pads if p.net})  # two legs of one button are one end
    need = {n for n, k in pads.items() if k > 1}
    have = need & ({s.net for s in board.segments} | {v.net for v in board.vias} | {z.net for z in board.zones})
    copper = f"copper on {len(have)} of {len(need)} nets that join two or more pads"
    if placed < 0.9 * total or not xs:
        state, todo = "not placed", 1
    elif len(have) < 0.1 * len(need):
        state, todo = "placed, not routed", 2
    elif len(have) < len(need):
        state, todo = "partly routed", 2
    else:
        state, todo = "routed, parts missing", 0
    if not todo and not parked and not lacking:
        print(f"STAGE routed: {total} parts, {copper}; open connections inside a net are a matter for DRC")
        return 0
    many = lambda items: ", ".join(items[:8]) + (f" and {len(items) - 8} more" if len(items) > 8 else "")
    print(f"STAGE {state}: {placed} of {total} parts are inside the outline, {copper}" if placed < total else f"STAGE {state}: {total} parts are inside the outline, {copper}")
    if not xs:
        print("    there is no board outline yet")
    if lacking:
        print(f"    not on the board at all: {many(lacking)}")
    if parked:
        print(f"    beside the outline: {many(parked)}")
    if not todo:
        return 2
    print("NEXT 1. schematic: ERC, wiring, calculation, and pins must be settled first; a change there undoes copper")
    print("NEXT 2. placement: " + ("outline, holes, and connectors, then " if todo == 1 else "") + "the input loop and the capacitors of each converter and chip, courtyards, screws, height")
    print("NEXT 3. routing: power and its return, then clocks and sense lines, then the rest; open connections are expected until then, every other DRC finding is not")
    return 2


def cmd_parity(args: argparse.Namespace) -> int:
    """Board and schematic join the same pads. Names alone do not count: an older KiCad or an import names nets differently."""
    board = _load_checked(args.board)
    if isinstance(board, str):
        return _err(board)
    try:
        want = {(d.get("ref", ""), d.get("pin", "")): n.get("name") or "" for n in read_xml(args.netlist).iter("net") for d in n.iter("node")}
    except (OSError, ET.ParseError) as exc:
        return _err(f"Netlist: {exc}")
    doubles = {r for r in board.twins if any(k[0] == r for k in want)}
    vague = {r for r in doubles if "*" in r or "?" in r or not r}
    want = {k: n for k, n in want.items() if k[0] not in doubles}
    board.footprints = {r: f for r, f in board.footprints.items() if r not in doubles}
    have = {(r, p.num): p.net for r, f in board.footprints.items() for p in f.pads if p.num and p.net}
    twice: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r, f in board.footprints.items():
        for p in f.pads:
            if p.num and p.net:
                twice[r, p.num].add(p.net)
    both = [k for k in want if k in have]
    if not both:
        return _err("Board and netlist have no connected pad in common.")
    lone = lambda net: net.lower().startswith("unconnected-")
    bad = len(doubles - vague)
    for r in sorted(doubles):
        print(f"{'REVIEW' if r in vague else 'VIOLATION'} {1 + len(board.twins[r])} footprints are called {r or '(empty)'}: nobody can tell which one the schematic means, so their pads were not compared")
    for side, mine, other, text in (("board", have, want, "joined on the board, apart in the schematic"), ("schematic", want, have, "joined in the schematic, apart on the board")):
        groups: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        for k in both:
            if not lone(mine[k]):
                groups[mine[k]][other[k]].append(".".join(k))
        for net, split in sorted(groups.items()):
            if len(split) > 1:
                bad += 1
                print(f"VIOLATION {text}: {_short(net)}: " + " | ".join(f"{_short(n)}: {', '.join(p[:4])}" + (f" and {len(p) - 4} more" if len(p) > 4 else "") for n, p in sorted(split.items(), key=lambda t: -len(t[1]))[:4]))
    bare = sorted(".".join(k) for k, net in want.items() if k not in have and not lone(net) and k[0] in board.footprints and any(p.num == k[1] for p in board.footprints[k[0]].pads))
    if bare:
        bad += 1
        print(f"VIOLATION no net on the board: {len(bare)} pad(s) that the schematic connects: {', '.join(bare[:10])}")
    extra = sorted(".".join(k) for k, net in have.items() if k not in want and not lone(net) and k[0] in {r for r, _ in want})
    if extra:
        bad += 1
        print(f"VIOLATION only on the board: {len(extra)} pad(s) have a net that the schematic does not know: {', '.join(extra[:10])}")
    for (r, num), nets in sorted(twice.items()):
        if len(nets) > 1:
            bad += 1
            print(f"VIOLATION pads of one number on different nets: {r}.{num}: {', '.join(sorted(_short(n) for n in nets))}")
    renamed = len({(want[k], have[k]) for k in both if want[k] != have[k] and not (lone(want[k]) and lone(have[k]))})
    if renamed and not bad:
        print(f"REVIEW {renamed} net(s) only have another name on the board; update the board from the schematic (F8) so that both say the same")
    print(f"PARITY: {len(both)} pads compared | contradictions: {bad} | renamed nets: {renamed}")
    return 1 if bad else 0


OLD_PIN = {"I": "input", "O": "output", "B": "bidirectional", "T": "tri_state", "P": "passive", "U": "unspecified", "W": "power_in", "w": "power_out", "C": "open_collector", "E": "open_emitter", "N": "no_connect"}


def symbol_pins(top: Path) -> tuple[dict[str, dict[str, tuple[str, str]]], dict[str, str]]:
    """Pin names and types from the symbols inside a schematic and its sheets: {symbol id or reference: {pin: (name, type)}} and descriptions.

    A board drawn by a script, or by an old KiCad, has nets on its pads and no pin names, and then every rule that looks for a name is blind."""
    found: dict[str, dict[str, tuple[str, str]]] = {}
    about: dict[str, str] = {}
    todo, seen = [top], set()
    while todo:
        path = todo.pop()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".sch":  # KiCad 5 and before: one cache library for the project
            lib: dict[str, dict[str, tuple[str, str]]] = {}
            for cache in path.parent.glob("*-cache.lib"):
                for part in re.split(r"^ENDDEF", cache.read_text(encoding="utf-8", errors="replace"), flags=re.M):
                    if name := re.search(r"^DEF\s+~?(\S+)", part, re.M):
                        lib[name[1]] = {m[2]: ("" if m[1] == "~" else m[1], OLD_PIN.get(m[3], "")) for m in re.finditer(r"^X\s+(\S+)\s+(\S+)(?:\s+\S+){8}\s+(\S)", part, re.M)}
            for part in re.findall(r"^\$Comp\n(.*?)^\$EndComp", text, re.M | re.S):
                if m := re.search(r"^L\s+(\S+)\s+(\S+)", part, re.M):
                    pins = lib.get(m[1]) or lib.get(m[1].replace(":", "_")) or lib.get(m[1].rsplit(":", 1)[-1])
                    for ref in (re.findall(r'Ref="([^"]+)"', part) or [m[2]]) if pins else ():  # in a sheet that is used twice the L line is only a template
                        if not ref.endswith("?"):
                            found[ref] = pins
            todo += [path.parent / m for m in re.findall(r'^F1 "([^"]+\.sch)"', text, re.M)]
            continue
        library: dict[str, tuple[dict[str, tuple[str, str]], str]] = {}
        placed = []
        for tag, blk in iter_top_blocks(text, {"lib_symbols", "symbol", "sheet"}):
            node = _tokenize_sexp(blk)
            if tag == "lib_symbols":
                for sym in _children(node, "symbol"):
                    pins = {str((_child(p, "number") or ["", ""])[1]): (str((_child(p, "name") or ["", ""])[1]), str(p[1])) for unit in [sym, *_children(sym, "symbol")] for p in _children(unit, "pin")}
                    words = {str(p[1]): str(p[2]) for p in _children(sym, "property") if len(p) > 2}
                    library[str(sym[1])] = ({k: ("" if n == "~" else n, t) for k, (n, t) in pins.items()}, words.get("Description") or words.get("ki_description") or "")
            elif tag == "sheet":
                todo += [path.parent / str(p[2]) for p in _children(node, "property") if len(p) > 2 and str(p[1]) in ("Sheetfile", "Sheet file")]
            else:
                placed.append(node)
        for node in placed:
            pins, words = library.get(str((_child(node, "lib_name") or _child(node, "lib_id") or ["", ""])[1]), ({}, ""))
            refs = {str((_child(p, "reference") or ["", ""])[1]) for prj in _children(_child(node, "instances") or [""], "project") for p in _children(prj, "path")}
            refs = {r for r in refs if r and not r.endswith("?")} or {str(p[2]) for p in _children(node, "property") if len(p) > 2 and str(p[1]) == "Reference"}  # only a template when the sheet is used several times
            for key in {str((_child(node, "uuid") or ["", ""])[1]), *refs} if pins else ():
                if key and not key.endswith("?"):
                    found[key], about[key] = pins, words
    return found, about


def cmd_netlist(args: argparse.Namespace) -> int:
    """A KiCad XML netlist made from the board file, for a schematic that the installed KiCad cannot open."""
    try:
        text = Path(args.board).read_text(encoding="utf-8")
        nets = {int(m[1]): m[2] for m in re.finditer(r'^\s*\(net (\d+) "?((?<=")(?:[^"\\]|\\.)*|[^\s()"]+)"?\)', text, re.M)}
        out, comps, sheets = ET.Element("export", version="E"), [], set()
        rows: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
        drawn = next((p for p in (Path(args.board).with_suffix(".kicad_sch"), Path(args.board).with_suffix(".sch")) if p.is_file()), None)
        symbols, words = symbol_pins(drawn) if drawn else ({}, {})
        filled = blank = 0
        for tag, blk in iter_top_blocks(text, {"footprint", "module"}):
            node = _tokenize_sexp(blk)
            props = {str(p[1]): str(p[2]) for p in _children(node, "property") if len(p) > 2} | {str(p[1]).capitalize(): str(p[2]) for p in _children(node, "fp_text") if len(p) > 2 and str(p[1]) in ("reference", "value")}
            ref, attrs, pads = props.get("Reference", ""), {str(x) for x in (_child(node, "attr") or [])[1:]}, _children(node, "pad")
            if not ref or "board_only" in attrs or not any(_child(p, "net") for p in pads):
                continue
            one = lambda key: str((_child(node, key) or ["", ""])[1])
            comp = ET.Element("comp", ref=ref)
            for key, val in (("value", props.get("Value", "")), ("footprint", str(node[1])), ("datasheet", props.get("Datasheet", ""))):
                ET.SubElement(comp, key).text = val
            fields = ET.SubElement(comp, "fields")
            for key, val in props.items():
                if key not in ("Reference", "Value", "Footprint", "Datasheet", "Description"):
                    ET.SubElement(fields, "field", name=key).text = val
            ET.SubElement(comp, "libsource", lib="", part="", description=props.get("Description", "") or one("descr"))
            uid = one("path").rsplit("/", 1)[-1]
            drawn_pins = uid and symbols.get(uid) or symbols.get(ref) or {}
            if not comp.find("libsource").get("description") or comp.find("libsource").get("description") == one("descr"):
                comp.find("libsource").set("description", uid and words.get(uid) or words.get(ref) or one("descr"))
            sheet = one("sheetname") or "/"
            sheets.add(sheet)
            ET.SubElement(comp, "sheetpath", names=sheet, tstamps="/")
            ET.SubElement(comp, "tstamps").text = one("path").rsplit("/", 1)[-1]
            for name, key in (("dnp", "dnp"), ("exclude_from_bom", "exclude_from_bom")):
                if key in attrs:
                    ET.SubElement(comp, "property", name=name)
            comps.append(comp)
            seen = set()
            pins = [(str(p[1]), str((_child(p, "pinfunction") or ["", ""])[1])) for p in pads]
            named = plain_names(pins) if _numbers_names(text) else [plain_name(fn) for _, fn in pins]
            for p, fn in zip(pads, named):
                _, net = _resolve_net_node(_child(p, "net"), nets)
                num = str(p[1])
                if net and num and num not in seen:
                    seen.add(num)
                    typ = str((_child(p, "pintype") or ["", ""])[1])
                    if not fn:
                        bare = not typ
                        fn, typ = drawn_pins.get(num, ("", ""))[0], typ or drawn_pins.get(num, ("", ""))[1]
                        filled, blank = filled + bool(fn or bare and typ), blank + (not fn and not typ)
                    rows[_decode_pcb_net(net)].append((ref, num, plain_name(fn), typ))
    except (OSError, UnicodeError, ValueError, IndexError) as exc:
        return _err(str(exc))
    if not comps or not rows:
        return _err("No part with a net on the board; there is nothing to make a netlist from.")
    design = ET.SubElement(out, "design")
    ET.SubElement(design, "tool").text = "Eeschema 9.0 style, written by pcb_audit.py"  # the pin numbers are already taken off
    ET.SubElement(design, "source").text = f"{Path(args.board).name} (from the board, not from the schematic)"
    for k, name in enumerate(sorted(sheets), 1):
        ET.SubElement(design, "sheet", number=str(k), name=name, tstamps="/")
    ET.SubElement(out, "components").extend(sorted(comps, key=lambda c: c.get("ref", "")))
    box = ET.SubElement(out, "nets")
    for code, (name, pins) in enumerate(sorted(rows.items()), 1):
        net = ET.SubElement(box, "net", code=str(code), name=name)
        for ref, num, fn, typ in pins:
            ET.SubElement(net, "node", ref=ref, pin=num, **({"pinfunction": fn} if fn else {}), **({"pintype": typ} if typ else {}))
    Path(args.out).write_bytes(ET.tostring(out, encoding="utf-8", xml_declaration=True))
    print(f"NETLIST {args.out}: {len(comps)} parts, {len(rows)} nets, made from the board file: what the schematic says beyond it is not in here" + (f"; names and types of {filled} pins come from the symbols in {drawn.name}" if filled else ""))
    if blank > filled and blank > 0.5 * sum(map(len, rows.values())):
        print(f"REVIEW {blank} pins have neither name nor type, in the board or in a schematic beside it: rules that look for pin names cannot see them")
    return 0


def cmd_noisy_plane(args: argparse.Namespace) -> int:
    """Length of fast/sensitive nets routed on the layer next to a switching or raw-battery pour."""
    board = _load_checked(args.board, all_zone_layers=True)
    if isinstance(board, str):
        return _err(board)
    try:
        noisy, victim = re.compile(f"(?:{args.noisy})$", re.I), re.compile(args.victims, re.I)
    except re.error as exc:
        return _err(f"Bad regex: {exc}")
    order = _stack_order(board)
    pours = []
    for z in board.zones:
        if z.net and noisy.match(_short(z.net, board)):
            for lyr, pts in z.polygons:
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                pours.append((order.index(lyr), min(xs), max(xs), min(ys), max(ys), pts, _short(z.net, board)))
    if not pours:
        return _err(f"No filled pour matches --noisy {args.noisy!r} (refill zones, or fix the net name).")
    hit: dict[str, float] = defaultdict(float)
    where: dict[str, set[str]] = defaultdict(set)
    seen = 0
    for s in board.segments:
        if not s.net or not victim.search(_short(s.net, board)) or s.layer not in order:
            continue
        seen += 1
        k = order.index(s.layer)
        ln = math.hypot(s.x2 - s.x1, s.y2 - s.y1)
        n = max(1, math.ceil(ln / 0.5))
        for i in range(n):
            t = (i + 0.5) / n
            x, y = s.x1 + (s.x2 - s.x1) * t, s.y1 + (s.y2 - s.y1) * t
            for lk, ax, bx, ay, by, pts, name in pours:
                if abs(lk - k) == 1 and ax <= x <= bx and ay <= y <= by and _in_poly(pts, x, y):
                    hit[s.net] += ln / n
                    where[s.net].add(name)
                    break
    if not seen:
        return _err(f"No routed net matches --victims {args.victims!r}.")
    bad = [n for n in sorted(hit, key=lambda q: -hit[q]) if hit[n] > args.max_mm]
    for n in bad:
        print(f"VIOLATION {_short(n, board)}: {hit[n]:.0f} mm next to {', '.join(sorted(where[n]))} pour on the adjacent layer (> {args.max_mm:g} mm)")
    print(f"NOISY PLANE: {seen} victim segments | violations: {len(bad)}")
    return 1 if bad else 0


def _stack_order(board: Board) -> list[str]:
    """Physical copper order; KiCad may list B.Cu before the inner layers."""
    inner = sorted((x for x in board.copper_layers if x.startswith("In")), key=lambda q: int(re.sub(r"\D", "", q)))
    return ["F.Cu"] + inner + ["B.Cu"]


def _raster(polys: list[list[tuple[float, float]]], x0: float, y0: float, nx: int, ny: int, g: float) -> list[bytearray]:
    """Scanline-fill polygons into rows of 0/1 cells."""
    rows = [bytearray(nx) for _ in range(ny)]
    for pts in polys:
        cross: dict[int, list[float]] = defaultdict(list)
        for i in range(len(pts)):
            (ax, ay), (bx, by) = pts[i], pts[i - 1]
            if ay == by:
                continue
            if ay > by:
                ax, ay, bx, by = bx, by, ax, ay
            slope = (bx - ax) / (by - ay)
            for j in range(max(0, math.ceil((ay - y0) / g - 0.5)), min(ny - 1, math.ceil((by - y0) / g - 0.5) - 1) + 1):
                cross[j].append(ax + (y0 + (j + 0.5) * g - ay) * slope)
        for j, xs in cross.items():
            xs.sort()
            for a, b in zip(xs[::2], xs[1::2]):
                i0, i1 = max(0, math.ceil((a - x0) / g - 0.5)), min(nx - 1, math.ceil((b - x0) / g - 0.5) - 1)
                if i1 >= i0:
                    rows[j][i0:i1 + 1] = b"\1" * (i1 - i0 + 1)
    return rows


NEAR8 = [(i, j, math.hypot(i, j)) for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]


def _plane_detour(plane: list[bytearray], a: tuple[int, int], b: tuple[int, int], limit: float) -> float:
    """Shortest path in cells from a to b inside the plane (A*); inf when longer than limit."""
    ny, nx = len(plane), len(plane[0])
    best = {a: 0.0}
    heap = [(math.dist(a, b), 0.0, a)]
    while heap:
        _, c, s = heapq.heappop(heap)
        if s == b:
            return c
        if c > best[s]:
            continue
        for i, j, w in NEAR8:
            t = (s[0] + i, s[1] + j)
            if 0 <= t[0] < nx and 0 <= t[1] < ny and plane[t[1]][t[0]]:
                if i and j and not plane[s[1]][t[0]] and not plane[t[1]][s[0]]:
                    continue  # both side cells are empty: this diagonal step would jump over a slanted slit
                z = c + w
                if z < best.get(t, math.inf) and z + math.dist(t, b) <= limit:
                    best[t] = z
                    heapq.heappush(heap, (z + math.dist(t, b), z, t))
    return math.inf


def _ground_polys(board: Board) -> dict[str, list[list[tuple[float, float]]]]:
    polys: dict[str, list[list[tuple[float, float]]]] = defaultdict(list)
    for z in board.zones:
        if _is_ground(z.net, board):
            for lyr, pts in z.polygons:
                polys[lyr].append(pts)
    return polys


def _touching_groups(cells: set[tuple[int, int]]) -> Iterator[set[tuple[int, int]]]:
    """Split a cell set into 8-connected groups (consumes the set)."""
    while cells:
        stack = [cells.pop()]
        group = set(stack)
        while stack:
            a = stack.pop()
            for i, j, _ in NEAR8:
                t = (a[0] + i, a[1] + j)
                if t in cells:
                    cells.discard(t)
                    group.add(t)
                    stack.append(t)
        yield group


def _plane_gaps(
    tracks: dict[tuple[str, str], list[Segment]],
    refs: dict[tuple[str, str], list[str]],
    polys: dict[str, list[list[tuple[float, float]]]],
    box: tuple[float, float, float, float],
    g: float,
    max_extra: float,
) -> dict[tuple[str, str], list[tuple[float, float, float, float, str]]]:
    """Per (net, layer): crossings whose way around the plane gap is too long, as (extra, gap, x, y, plane)."""
    x0, y0, x1, y1 = box
    nx, ny = int((x1 - x0) / g) + 1, int((y1 - y0) / g) + 1
    grid = {lyr: _raster(polys[lyr], x0, y0, nx, ny, g) for lyr in {r for v in refs.values() for r in v}}
    reach = max(20.0, 2 * max_extra) / g  # search radius for the way around a gap
    out = {}
    for key, layers in refs.items():
        path = set()
        for s in tracks[key]:
            n = max(1, math.ceil(math.hypot(s.x2 - s.x1, s.y2 - s.y1) / (g / 2)))
            for i in range(n + 1):
                path.add((math.floor((s.x1 + (s.x2 - s.x1) * i / n - x0) / g), math.floor((s.y1 + (s.y2 - s.y1) * i / n - y0) / g)))
        options = []
        for ref in layers:
            plane = grid[ref]
            void = {c for c in path if not (0 <= c[0] < nx and 0 <= c[1] < ny and plane[c[1]][c[0]])}
            solid = path - void
            hits = []
            for hole in _touching_groups(void):
                rim = {(a[0] + i, a[1] + j) for a in hole for i, j, _ in NEAR8} & solid
                sides = list(_touching_groups(rim))  # each group is one place where the track enters or leaves the gap
                worst = None  # a branched track may cross to several sides; judge the worst crossing
                for m, one in enumerate(sides):
                    for two in sides[:m]:
                        gap, a, b = min((math.dist(p, q), p, q) for p in one for q in two)
                        way = _plane_detour(plane, a, b, gap + reach)
                        if worst is None or way - gap > worst[0] - worst[1]:
                            worst = (way, gap, a)
                if worst and (worst[0] - worst[1]) * g > max_extra:  # None: the track ends inside the gap (its own via or pad)
                    way, gap, a = worst
                    hits.append(((way - gap) * g, gap * g, a[0] * g + x0, a[1] * g + y0, ref))
            options.append(hits)
        out[key] = min(options, key=len)
    return out


def cmd_return_path(args: argparse.Namespace) -> int:
    """Signals that cross a gap in the adjacent ground plane and force the return current around it."""
    board = _load_checked(args.board, all_zone_layers=True)
    if isinstance(board, str):
        return _err(board)
    if len(board.edge_points) < 2:
        return _err("No Edge.Cuts outline found.")
    if args.grid_mm <= 0:
        return _err("--grid-mm must be positive.")
    try:
        want = re.compile(args.nets or ".", re.I)
    except re.error as exc:
        return _err(f"Bad --nets regex: {exc}")
    tag = "VIOLATION" if args.nets else "REVIEW"  # a slow button net may cross a gap; only nets named by the designer are a gate
    xs, ys = [p[0] for p in board.edge_points], [p[1] for p in board.edge_points]
    box = (min(xs), min(ys), max(xs), max(ys))
    order, polys = _stack_order(board), _ground_polys(board)
    routed: dict[str, float] = defaultdict(float)
    for s in board.segments:
        if not _is_ground(s.net, board):
            routed[s.layer] += math.hypot(s.x2 - s.x1, s.y2 - s.y1)
    if args.planes:
        planes = [x.strip() for x in args.planes.split(",") if x.strip()]
        if any(p not in polys for p in planes):
            return _err(f"--planes: no filled ground pour on {', '.join(p for p in planes if p not in polys)} (refill zones?).")
    else:  # a real plane is mostly copper and carries almost no signal routing; a leftover pour between tracks is not one
        g = 0.5  # coverage needs no fine grid
        nx, ny = int((box[2] - box[0]) / g) + 1, int((box[3] - box[1]) / g) + 1
        every = [0] * ny  # cells poured on any layer: board area that also fits L-shaped outlines
        for lyr in order:
            rows = _raster([pts for z in board.zones for q, pts in z.polygons if q == lyr], box[0], box[1], nx, ny, g)
            every = [a | int.from_bytes(row, "big") for a, row in zip(every, rows)]
        need = max(0.5 * sum(a.bit_count() for a in every), 0.1 * nx * ny)
        total = sum(routed.values()) or 1.0
        planes = [p for p in order if p in polys and routed[p] <= 0.02 * total and sum(map(sum, _raster(polys[p], box[0], box[1], nx, ny, g))) >= need]
    if not planes:
        return _err("No solid ground plane found (>= 50% ground copper, almost no tracks). Name one with --planes, or review return paths by eye.")

    poured = {z.net for z in board.zones}
    tracks: dict[tuple[str, str], list[Segment]] = defaultdict(list)
    for s in board.segments:
        if s.net and s.net not in poured and not _is_ground(s.net, board) and s.layer in order and want.search(_short(s.net, board)):
            tracks[s.net, s.layer].append(s)
    if not tracks:
        return _err(f"No routed signal net matches --nets {args.nets or '.'!r}.")
    refs, skipped = {}, defaultdict(int)
    for net, lyr in tracks:
        k = order.index(lyr)
        near = [order[q] for q in (k - 1, k + 1) if 0 <= q < len(order) and order[q] in planes]
        if near:
            refs[net, lyr] = near
        else:
            skipped[lyr] += 1
    first = _plane_gaps(tracks, refs, polys, box, args.grid_mm, args.max_extra_mm)
    # A coarse cell can cut a thin but real copper bridge, so every finding must repeat on a grid twice as fine.
    again = _plane_gaps(tracks, {k: refs[k] for k, v in first.items() if v}, polys, box, args.grid_mm / 2, args.max_extra_mm)
    found = sorted(((*hit, _short(net, board), lyr) for (net, lyr), hits in again.items() for hit in hits), reverse=True)
    far = max(20.0, 2 * args.max_extra_mm)
    for extra, gap, x, y, ref, name, lyr in found:
        print(f"{tag} {name} {lyr}: crosses a {gap:.1f} mm gap in {ref} near ({x:.1f}, {y:.1f}); return current detours {f'> {far:.0f}' if extra == math.inf else f'{extra:.0f}'} mm")
    for lyr, n in sorted(skipped.items()):
        print(f"REVIEW {n} net(s) on {lyr} were NOT checked: no solid ground plane next to that layer")
    if not refs:
        return _err("No selected net runs next to a solid ground plane.")
    print(f"RETURN PATH: planes {', '.join(planes)} | {len(refs)} net-layer routes checked, {sum(skipped.values())} not | {'violations' if args.nets else 'to review'}: {len(found)} | vias that change planes are not checked")
    if found and args.nets:
        return 1
    if skipped and args.nets:
        return _err("Some of the named nets run on a layer without a ground plane next to it; review their return path by eye.")
    return 0


def _cross(s: Segment, t: Segment) -> bool:
    """True when two track centerlines cross."""
    def side(ax: float, ay: float, bx: float, by: float, x: float, y: float) -> float:
        return (bx - ax) * (y - ay) - (by - ay) * (x - ax)
    return (side(s.x1, s.y1, s.x2, s.y2, t.x1, t.y1) * side(s.x1, s.y1, s.x2, s.y2, t.x2, t.y2) < 0
            and side(t.x1, t.y1, t.x2, t.y2, s.x1, s.y1) * side(t.x1, t.y1, t.x2, t.y2, s.x2, s.y2) < 0)


def _net_necks(board: Board, net: str, segs: list[Segment], vias: list[Via], pads: list[Pad]) -> dict[tuple[str, str], float]:
    """Widest track width that still connects each pair of pads (maximum-bottleneck path); pads and vias count as wide."""
    parent: dict[Any, Any] = {}

    def find(a: Any) -> Any:
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    names: dict[Any, set[str]] = defaultdict(set)
    for i, p in enumerate(pads):
        names[find(("p", i))].add(f"{p.ref}.{p.num}")
    for i in range(len(vias)):
        find(("v", i))
    necks: dict[tuple[str, str], float] = {}

    def join(a: Any, b: Any, width: float) -> None:
        a, b = find(a), find(b)
        if a == b:
            return
        for x in names[a]:
            for y in names[b]:
                if x != y:
                    key = (x, y) if x < y else (y, x)
                    necks[key] = max(necks.get(key, 0.0), width)
        parent[b] = a
        names[a] |= names.pop(b, set())

    for i, p in enumerate(pads):
        for j, q in enumerate(pads[:i]):
            if p.layers & q.layers and (_pt_rot_rect_dist(p.wx, p.wy, q) <= 0 or _pt_rot_rect_dist(q.wx, q.wy, p) <= 0):
                join(("p", j), ("p", i), 99.0)
        for j, v in enumerate(vias):
            if _pt_rot_rect_dist(v.x, v.y, p) <= v.size / 2 and p.layers & set(_via_layer_set(v, board.copper_layers)):
                join(("p", i), ("v", j), 99.0)
    done: list[tuple[int, Segment]] = []
    for i, s in sorted(enumerate(segs), key=lambda q: -q[1].width):
        me = ("s", i)
        find(me)
        for j, t in done:
            if s.layer != t.layer:
                continue
            # joined when centerlines cross or one ends inside the other track, not when the edges merely touch
            if _cross(s, t) or min(_pt_seg_dist(s.x1, s.y1, t.x1, t.y1, t.x2, t.y2)[0], _pt_seg_dist(s.x2, s.y2, t.x1, t.y1, t.x2, t.y2)[0]) <= t.width / 2 or min(
                _pt_seg_dist(t.x1, t.y1, s.x1, s.y1, s.x2, s.y2)[0], _pt_seg_dist(t.x2, t.y2, s.x1, s.y1, s.x2, s.y2)[0]) <= s.width / 2:
                join(("s", j), me, s.width)
        for j, v in enumerate(vias):
            if s.layer in _via_layer_set(v, board.copper_layers) and _pt_seg_dist(v.x, v.y, s.x1, s.y1, s.x2, s.y2)[0] <= v.size / 2:
                join(("v", j), me, s.width)
        n = max(1, math.ceil(math.hypot(s.x2 - s.x1, s.y2 - s.y1) / 0.1))
        for j, p in enumerate(pads):
            if s.layer in p.layers and _pt_seg_dist(p.wx, p.wy, s.x1, s.y1, s.x2, s.y2)[0] <= math.hypot(p.sx, p.sy) / 2:
                if any(_pt_rot_rect_dist(s.x1 + (s.x2 - s.x1) * m / n, s.y1 + (s.y2 - s.y1) * m / n, p) <= 0.025 for m in range(n + 1)):
                    join(("p", j), me, s.width)
        done.append((i, s))
    return necks


def cmd_layout_diff(args: argparse.Namespace) -> int:
    """What a re-route silently changed on nets that exist in both layouts: narrower necks, longer tracks, extra vias."""
    try:
        want = re.compile(args.nets or ".", re.I)
    except re.error as exc:
        return _err(f"Bad --nets regex: {exc}")
    sides = []
    for raw in (args.old, args.new):
        board = _load_checked(raw, all_zone_layers=True)
        if isinstance(board, str):
            return _err(f"{raw}: {board}")
        segs: dict[str, list[Segment]] = defaultdict(list)
        vias: dict[str, list[Via]] = defaultdict(list)
        pads: dict[str, list[Pad]] = defaultdict(list)
        for s in board.segments:
            segs[s.net].append(s)
        for v in board.vias:
            vias[v.net].append(v)
        for fp in board.footprints.values():
            for p in fp.pads:
                if p.net and not _is_ground(p.net, board) and not p.net.startswith("unconnected-") and want.search(_short(p.net, board)):
                    pads[p.net].append(p)
        sides.append((board, segs, vias, pads, {z.net for z in board.zones}))
    old, new = sides
    common = sorted(n for n in old[3] if n in new[3] and (old[1][n] or new[1][n] or n in old[4] or n in new[4]))
    if not common:
        return _err("No routed net with the same name in both boards.")
    gone = sorted(_short(n, old[0]) for n in old[3] if n not in new[3])
    if gone:
        print(f"REVIEW {len(gone)} net(s) no longer exist under the same name: {', '.join(gone[:5])}")
    bad = notes = poured = 0
    shape = lambda q, n: Counter([(s.layer, *sorted([(round(s.x1, 3), round(s.y1, 3)), (round(s.x2, 3), round(s.y2, 3))]), round(s.width, 3)) for s in q[1][n]] + [(round(v.x, 3), round(v.y, 3), v.size, v.drill) for v in q[2][n]])
    touched = sorted({_short(n, new[0]) for n in {*old[1], *new[1], *old[2], *new[2]} if n and shape(old, n) != shape(new, n)})
    spot = lambda q: {f.ref: (round(f.fx, 3), round(f.fy, 3), round(f.deg % 360, 2), f.layer) for f in q[0].footprints.values()}
    was, now = spot(old), spot(new)
    moved = sorted(r for r in was if r in now and was[r] != now[r])
    print(f"TOUCHED {len(touched)} net(s) with other tracks or vias: {', '.join(touched[:15]) or 'none'}" + (f" and {len(touched) - 15} more" if len(touched) > 15 else "")
          + f" | moved parts: {', '.join(moved[:10]) or 'none'} | added: {', '.join(sorted(set(now) - set(was))[:10]) or 'none'} | removed: {', '.join(sorted(set(was) - set(now))[:10]) or 'none'}")
    unplanned = missing = 0
    if args.plan:
        try:
            items = json.loads(Path(args.plan).read_text(encoding="utf-8"))["changes"] if Path(args.plan).is_file() else None
            said = [(key, str(pat)) for i in items or [] for key in ("pins", "parts", "nets", "layout") for pat in i.get(key) or []]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return _err(f"Plan {args.plan}: {exc!r}")
        fits = lambda name, *keys: any(k in keys and fnmatch.fnmatchcase(name, pat) for k, pat in said)
        parts = {r for r in {*was, *now} if fits(r, "parts", "layout")}
        nets = {_short(p.net, q[0]) for q in sides for r, f in q[0].footprints.items() for p in f.pads if p.net and (r in parts or fits(f"{r}.{p.num}", "pins"))}  # a planned pin opens its own net, not the whole chip
        stray_parts = sorted(r for r in {*moved, *(set(was) ^ set(now))} if r not in parts)
        stray_nets = [n for n in touched if n not in nets and not fits(n, "nets", "layout") and not _is_ground(n, new[0]) and not n.upper().startswith("EARTH")]
        if items is None and not (touched or moved or set(was) ^ set(now)):
            pass
        elif items is None:
            missing = 1
            print(f"MISSING no plan at {args.plan}: nobody wrote down why this copper and these parts changed")
        elif stray_parts or stray_nets:
            unplanned = 1
            print("VIOLATION unplanned layout change: " + "; ".join(f"{what} {', '.join(x[:12])}" + (f" and {len(x) - 12} more" if len(x) > 12 else "") for what, x in (("parts", stray_parts), ("nets", stray_nets)) if x) + ". Undo it, or add it to the plan with a reason ('layout')")
        for key, pat in said:
            if key == "layout" and not fnmatch.filter([*touched, *moved, *(set(was) ^ set(now))], pat):
                unplanned = 1
                print(f"VIOLATION planned layout change of {pat} did not happen")
    for net in common:
        name = _short(net, new[0])
        if net in old[4] or net in new[4]:
            poured += 1
            ta, tb = (min((q.width for q in side[1][net]), default=0.0) for side in (old, new))
            if ta and tb and tb < ta * (1 - args.neck_pct / 100):
                notes += 1
                print(f"REVIEW {name}: thinnest track went {ta:.2f} -> {tb:.2f} mm (poured net; re-run copper_solver.py)")
        else:
            a, b = (_net_necks(q[0], net, q[1][net], q[2][net], q[3][net]) for q in (old, new))
            size = {f"{p.ref}.{p.num}": min(p.sx, p.sy) for p in new[3][net]}
            drop = {k: b[k] / a[k] for k in a if k in b and b[k] < a[k] * (1 - args.neck_pct / 100)}
            if drop:
                # a short taper into a fine-pitch pad is normal practice, so it never fails the check
                thin = sum(math.hypot(q.x2 - q.x1, q.y2 - q.y1) for q in new[1][net] if q.width <= max(b[k] for k in drop) + 1e-9)
                real = {k: v for k, v in drop.items() if a[k] < 99 and (thin > 5.0 or b[k] < 0.6 * min(size.get(q, 9.0) for q in k))}
                was = lambda k: f"{a[k]:.2f}" if a[k] < 99 else "direct pad/via contact"  # no old track width to compare with
                pool = real or drop
                low = min(pool.values())
                pairs = sorted((k for k in pool if pool[k] <= low + 1e-9), key=lambda k: (-sum(q[0] in "LQUJ" for q in k), k))
                gate = bool(real) and bool(args.nets)
                bad += gate
                notes += not gate
                more = f" and {len(pairs) - 1} more pad pair(s)" if len(pairs) > 1 else ""
                print(f"{'VIOLATION' if gate else 'REVIEW'} {name}: narrowest copper {pairs[0][0]} to {pairs[0][1]}{more} went {was(pairs[0])} -> {b[pairs[0]]:.2f} mm, {thin:.1f} mm of track that thin" + ("" if real or a[pairs[0]] >= 99 else " (may be a taper into a fine-pitch pad)"))
            lost = [k for k in a if k not in b and all(q in size for q in k)]
            if lost:
                bad += bool(args.nets)
                notes += not args.nets
                print(f"{'VIOLATION' if args.nets else 'REVIEW'} {name}: {lost[0][0]} and {lost[0][1]} were joined by tracks before and are not now")
        la, lb = (sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in q[1][net]) for q in (old, new))
        va, vb = len(old[2][net]), len(new[2][net])
        grew = lb > la * (1 + args.length_pct / 100) and lb - la > 5.0
        if grew or vb >= va + 3:
            notes += 1
            print(f"REVIEW {name}: track {la:.0f} -> {lb:.0f} mm, vias {va} -> {vb}")
    print(f"LAYOUT DIFF: {len(common)} common nets | violations: {bad} | to review: {notes} | {poured} poured net(s): re-run copper_solver.py with the same rules")
    if not bad and args.nets and (gone or poured):
        return _err("Some of the named nets are poured or renamed, so their neck was not compared.")
    return 1 if bad or unplanned else 2 if missing else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_y = sub.add_parser("proximity", help="Audit pin-pair distance rules.")
    p_y.add_argument("board", help=".kicad_pcb")
    p_y.add_argument("rules", help="JSON proximity rules file")
    p_y.set_defaults(func=cmd_proximity)

    p_v = sub.add_parser("mounting-holes", help="Check outer-layer foreign copper under mounting holes/washers.")
    p_v.add_argument("board", help=".kicad_pcb")
    p_v.add_argument("--radius-mm", type=float, help="Copper-free radius (default: washer of the screw size in the footprint name + 0.5 mm, else 5 mm)")
    p_v.add_argument("--hole-prefix", default="H", help="Mounting hole ref prefix (default H)")
    p_v.add_argument("--allow-no-holes", action="store_true", help="Warn instead of failing if no holes exist")
    p_v.set_defaults(func=cmd_mounting_holes)

    p_d = sub.add_parser("density", help="Board outline, inverted arcs, out-of-board parts, and cell density.")
    p_d.add_argument("board", help=".kicad_pcb")
    p_d.add_argument("--grid-mm", type=float, default=10.0, help="Grid cell size (mm)")
    p_d.add_argument("--max-cell-pct", type=float, default=60.0, help="Pad density threshold per cell (%%, default 60)")
    p_d.add_argument("--strict", action="store_true", help="Return rc=1 on dense cells (bad arcs always fail)")
    p_d.set_defaults(func=cmd_density)

    p_r = sub.add_parser("trace-drop", help="Copper trace/via resistance, voltage drop, and neck width check.")
    p_r.add_argument("board", help=".kicad_pcb")
    p_r.add_argument("rules", help="JSON trace-drop rules file")
    p_r.add_argument("--oz", type=float, default=1.0, help="Outer copper weight (default 1.0 oz)")
    p_r.add_argument("--inner-oz", type=float, default=None, help="Inner copper weight for In*.Cu (defaults to --oz)")
    p_r.add_argument("--temp-c", type=float, default=60.0, help="Copper temperature (default 60 C)")
    p_r.add_argument("--via-mohm", type=float, default=1.1, help="Single-via resistance (default 1.1 mOhm)")
    p_r.set_defaults(func=cmd_trace_drop)

    p_a = sub.add_parser("assembly-limits", help="Board size, rails, fiducials, and edge MLCCs vs. your assembler's published limits.")
    p_a.add_argument("board", help=".kicad_pcb")
    p_a.add_argument("--min-board", default="", help="Assembler minimum board/panel size, e.g. 70x70 (mm); omitted = not checked")
    p_a.add_argument("--rail-mm", type=float, default=5.0, help="Component-free handling rail (default 5.0 mm)")
    p_a.add_argument("--min-fiducials", type=int, default=3, help="Required fiducials (default 3)")
    p_a.add_argument("--fiducial-edge-mm", type=float, default=3.35, help="Fiducial center to edge (default 3.35 mm)")
    p_a.add_argument("--mlcc-edge-mm", type=float, default=5.0, help="Report 0805+ MLCCs closer than this to an edge")
    p_a.add_argument("--hole-prefix", default="H", help="Mounting hole ref prefix to ignore (default H)")
    p_a.set_defaults(func=cmd_assembly_limits)

    p_b = sub.add_parser("via-budget", help="Vias per signal net, with a tighter budget for safety/fault nets.")
    p_b.add_argument("board", help=".kicad_pcb")
    p_b.add_argument("--critical", required=True, help="Regex for safety, fault, and enable nets, e.g. 'ESTOP|FAULT|_EN$'")
    p_b.add_argument("--max-critical", type=int, default=8, help="Via limit on critical nets (default 8)")
    p_b.add_argument("--max-other", type=int, default=14, help="Via limit on other signal nets (default 14)")
    p_b.set_defaults(func=cmd_via_budget)

    p_g = sub.add_parser("esd-ground", help="Ground vias next to each TVS/ESD clamp.")
    p_g.add_argument("board", help=".kicad_pcb")
    p_g.add_argument("--refs", required=True, help="Clamp references, e.g. D1,D2,U7")
    p_g.add_argument("--radius-mm", type=float, default=1.2, help="Via center to ground-pad edge (default 1.2 mm)")
    p_g.add_argument("--min-vias", type=int, default=2, help="Required ground vias (default 2)")
    p_g.set_defaults(func=cmd_esd_ground)

    p_c = sub.add_parser("decoupling", help="Nearest ground-referenced capacitor to every IC supply pin, and each crystal beside its chip (no rule list needed).")
    p_c.add_argument("board", help=".kicad_pcb")
    p_c.add_argument("--netlist", help="KiCad XML netlist, used for pin types when the PCB lacks them")
    p_c.add_argument("--max-mm", type=float, default=5.0, help="Pad-to-pad limit (default 5 mm screening; aim for <= 2 mm)")
    p_c.add_argument("--crystal-mm", type=float, default=10.0, help="Crystal pin to chip pin: a question above this, a violation above twice this (default 10 mm)")
    p_c.set_defaults(func=cmd_decoupling)

    p_n = sub.add_parser("noisy-plane", help="Fast nets routed next to a switching or raw-battery pour.")
    p_n.add_argument("board", help=".kicad_pcb")
    p_n.add_argument("--noisy", required=True, help="Regex for noisy pour nets, e.g. 'VBUS|SW\\d*'")
    p_n.add_argument("--victims", required=True, help="Regex for fast/sensitive nets, e.g. 'SCK|CS|ADC'")
    p_n.add_argument("--max-mm", type=float, default=10.0, help="Allowed length (default 10 mm)")
    p_n.set_defaults(func=cmd_noisy_plane)

    p_t = sub.add_parser("return-path", help="Signals crossing a gap in the adjacent ground plane.")
    p_t.add_argument("board", help=".kicad_pcb with filled zones")
    p_t.add_argument("--nets", default="", help="Regex of fast/critical nets that must pass; without it every net is only listed for review")
    p_t.add_argument("--planes", default="", help="Plane layers, e.g. In1.Cu (default: found automatically)")
    p_t.add_argument("--max-extra-mm", type=float, default=6.0, help="Allowed extra return path (default 6 mm; use 2-3 for fast edges)")
    p_t.add_argument("--grid-mm", type=float, default=0.2, help="Raster size (default 0.2 mm)")
    p_t.set_defaults(func=cmd_return_path)

    p_f = sub.add_parser("layout-diff", help="Before/after a re-route: narrower necks, longer tracks, extra vias per net.")
    p_f.add_argument("old", help="Last accepted .kicad_pcb")
    p_f.add_argument("new", help="Re-routed .kicad_pcb")
    p_f.add_argument("--nets", default="", help="Regex of nets whose neck must not shrink; without it changes are only listed for review")
    p_f.add_argument("--plan", default="", help="design/change-plan.json: parts and nets outside its pins, parts, nets, and layout must not change")
    p_f.add_argument("--neck-pct", type=float, default=20.0, help="Allowed neck shrink in percent (default 20)")
    p_f.add_argument("--length-pct", type=float, default=20.0, help="Track growth worth a review note (default 20)")
    p_f.set_defaults(func=cmd_layout_diff)

    p_k = sub.add_parser("board-mate", help="Verify connector pin alignment between main and daughterboard.")
    p_k.add_argument("main", help="Main .kicad_pcb")
    p_k.add_argument("daughter", help="Daughter .kicad_pcb")
    p_k.add_argument("--dx", type=float, required=True, help="Daughterboard X offset (mm)")
    p_k.add_argument("--dy", type=float, required=True, help="Daughterboard Y offset (mm)")
    p_k.add_argument("--pairs", required=True, help="Connector pairs: J1:J2,J3:J4")
    p_k.add_argument("--tol-mm", type=float, default=0.15, help="Allowable misalignment (default 0.15 mm)")
    p_k.set_defaults(func=cmd_board_mate)

    p_p = sub.add_parser("progress", help="How far an unfinished board is: placed, partly routed, routed; exit code 2 until every net has copper.")
    p_p.add_argument("board", help=".kicad_pcb")
    p_p.add_argument("--netlist", help="Netlist XML: parts that are not on the board yet count as not placed")
    p_p.set_defaults(func=cmd_progress)

    p_q = sub.add_parser("parity", help="Board and schematic join the same pads, whatever the nets are called.")
    p_q.add_argument("board", help=".kicad_pcb")
    p_q.add_argument("netlist", help="Netlist XML exported from the schematic")
    p_q.set_defaults(func=cmd_parity)

    p_n = sub.add_parser("netlist", help="Write a KiCad XML netlist from the board file (for a schematic of a newer KiCad, or without kicad-cli).")
    p_n.add_argument("board", help=".kicad_pcb")
    p_n.add_argument("--out", required=True, help="Netlist XML to write")
    p_n.set_defaults(func=cmd_netlist)

    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = build_parser()
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
