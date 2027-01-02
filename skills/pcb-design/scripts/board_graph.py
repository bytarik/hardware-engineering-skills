#!/usr/bin/env python3
"""Unified Board Graph engine: single-source bipartite circuit graph + 7 independent electrical/physical checks (stdlib only, EXPERIMENTAL).

Usage:
  board_graph.py draft <netlist.xml> --out design/board-graph.json [--force]
  board_graph.py import-blocks <blocks.json> <netlist.xml> --out design/board-graph.json [--force]
  board_graph.py check <board-graph.json> <netlist.xml> [--board board.kicad_pcb] [--block NAME]
                       [--checks c1,c2,...] [--strict] [--out report.json]

Schema & invariants: assets/board-graph-schema.md
Exit codes: 0 all checks clean | 1 at least one violation | 2 uncheckable (missing data, coverage gap, or solver unavailable).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from netlist_rules import Uncheckable, is_ground, ohms, short

SCHEMA_VERSION = 1

VALID_STAGES = ("schematic", "layout_locked", "verified")
VALID_BLOCK_TYPES = (
    "buck", "boost", "linear", "series", "switch",
    "half_bridge", "three_phase_bridge", "filter", "clamp",
    "load", "mcu", "interface", "sensor", "analog", "other",
)
VALID_NODE_KINDS = (
    "ic", "regulator_buck", "regulator_boost", "regulator_linear",
    "mosfet_n", "mosfet_p", "diode", "tvs", "fuse", "inductor", "bead",
    "capacitor", "resistor", "crystal", "connector", "sensor", "switch",
    "thermistor", "other",
)

# Active/power designator prefixes that must be owned by a block (never silently orphaned).
ACTIVE_REF_RE = re.compile(r"^(U|IC|Q|L|F|K|T|PS|VR|RT|PTC|TVS|MOV|Y)\d")
RAIL_TOUCH_REF_RE = re.compile(r"^(D|FB)\d")

UNIT_SCALE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "\u00b5": 1e-6, "\u03bc": 1e-6, "m": 1e-3, "": 1.0}

# Built-in standard logic families (JEDEC / common datasheet thresholds).
BUILTIN_LOGIC_FAMILIES: dict[str, dict[str, float | bool]] = {
    "CMOS_1V8": {"vdd": 1.8, "vil_max": 0.63, "vih_min": 1.17, "vol_max": 0.45, "voh_min": 1.35, "open_drain": False},
    "CMOS_3V3": {"vdd": 3.3, "vil_max": 0.99, "vih_min": 2.31, "vol_max": 0.40, "voh_min": 2.90, "open_drain": False},
    "CMOS_5V":  {"vdd": 5.0, "vil_max": 1.50, "vih_min": 3.50, "vol_max": 0.50, "voh_min": 4.40, "open_drain": False},
    "TTL_5V":   {"vdd": 5.0, "vil_max": 0.80, "vih_min": 2.00, "vol_max": 0.40, "voh_min": 2.40, "open_drain": False},
    "I2C_3V3":  {"vdd": 3.3, "vil_max": 0.99, "vih_min": 2.31, "vol_max": 0.40, "voh_min": 2.90, "open_drain": True},
    "I2C_5V":   {"vdd": 5.0, "vil_max": 1.50, "vih_min": 3.50, "vol_max": 0.40, "voh_min": 4.40, "open_drain": True},
}

# Required datasheet limits per block role.
BLOCK_LIMIT_NEEDS: dict[str, tuple[str, ...]] = {
    "buck": ("vin_min", "vin_max", "iout_max", "ilim_min", "fsw_khz", "rds_hs_mohm", "rds_ls_mohm", "tj_max", "rth_ja"),
    "boost": ("vin_min", "vin_max", "iout_max", "ilim_min", "fsw_khz", "rds_ls_mohm", "tj_max", "rth_ja"),
    "inductor": ("isat_a", "irms_a", "dcr_mohm"),
    "linear": ("vin_max", "vdo_v", "iout_max", "tj_max", "rth_ja"),
    "series": ("i_max_a",),
    "switch": ("vds_max", "rds_hot_mohm", "tj_max", "rth_ja"),
    "half_bridge": ("vds_max", "rds_hot_mohm", "t_on_ns", "t_off_ns", "qg_nc", "tj_max", "rth_ja"),
    "three_phase_bridge": ("vds_max", "rds_hot_mohm", "t_on_ns", "t_off_ns", "qg_nc", "tj_max", "rth_ja"),
    "clamp": ("vrwm", "vc_max"),
    "filter": ("dcr_mohm", "isat_a", "irms_a"),
}

POSITIVE_LIMIT_KEYS = {
    "vin_max", "iout_max", "ilim_min", "ilim_max", "fsw_khz", "rds_hs_mohm", "rds_ls_mohm",
    "rds_hot_mohm", "rds_25_mohm", "tj_max", "rth_ja", "rth_jc", "isat_a", "irms_a",
    "dcr_mohm", "vdo_v", "i_max_a", "p_max_w", "vds_max", "vgs_max", "vrwm", "vc_max",
    "v_abs_max", "r_mohm", "c_eff_uf", "t_ss_ms", "i2t_a2s",
}

ALLOWED_TOP_KEYS = {
    "schema_version", "board", "ambient_c", "copper_oz", "enclosure_c_per_w",
    "trace_rise_c", "r_tol", "supplies", "logic_families", "nets", "nodes", "blocks",
    "fmea_targets", "accepted_assumptions", "evidence",
}


def parse_si(value: str, unit: str) -> float | None:
    """Parse engineering values: '2,2uF 100V' -> 2.2e-6, '4n7' -> 4.7e-9, '68uH 2A' -> 6.8e-5."""
    v = value.strip().replace(",", ".")
    if m := re.match(r"(\d+)([pnu\u00b5\u03bcm])(\d+)", v):
        return float(f"{m[1]}.{m[3]}") * UNIT_SCALE[m[2]]
    if m := re.match(rf"(\d+(?:\.\d+)?)\s*([pnu\u00b5\u03bcm])(?:{unit})?(?![A-Za-z])", v):
        return float(m[1]) * UNIT_SCALE[m[2]]
    return None


def parse_range(x: Any, label: str = "range") -> tuple[float, float]:
    """Parse a scalar or [min, max] pair; raises Uncheckable on invalid or reversed range."""
    if isinstance(x, bool) or x is None:
        raise Uncheckable(f"invalid {label}: {x!r}")
    if isinstance(x, (int, float)):
        val = float(x)
        if not math.isfinite(val):
            raise Uncheckable(f"non-finite {label}: {x!r}")
        return val, val
    if isinstance(x, (list, tuple)) and len(x) >= 2:
        try:
            vals = [float(v) for v in x]
        except (TypeError, ValueError) as exc:
            raise Uncheckable(f"invalid {label}: {x!r}") from exc
        if not all(math.isfinite(v) for v in vals):
            raise Uncheckable(f"non-finite {label}: {x!r}")
        if any(vals[i] > vals[i + 1] for i in range(len(vals) - 1)):
            raise Uncheckable(f"reversed {label}: {vals!r} (must be non-decreasing)")
        return vals[0], vals[-1]
    raise Uncheckable(f"invalid {label}: {x!r}")


@dataclass
class PinData:
    ref: str
    pin: str
    net: str
    fn: str
    kicad_type: str


@dataclass
class ComponentNode:
    ref: str
    value: str
    footprint: str
    sheet: str
    about: str
    pins: dict[str, PinData] = field(default_factory=dict)
    # Spec-provided fields (never duplicated from netlist):
    kind: str = ""
    source: str = ""
    limits: dict[str, Any] = field(default_factory=dict)
    pin_specs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def is_a(self, prefix: str) -> bool:
        return bool(re.match(prefix + r"\d", self.ref))

    def pin_net(self, fn_pattern: str) -> str | None:
        for p in self.pins.values():
            if re.fullmatch(fn_pattern, p.fn, re.I):
                return p.net
        return None

    def pins_on(self, net: str) -> list[str]:
        return [f"{self.ref}.{p.pin}" for p in self.pins.values() if p.net == net]

    def other_nets(self, net: str) -> list[str]:
        return [p.net for p in self.pins.values() if p.net != net]


@dataclass
class NetNode:
    name: str
    short_name: str
    terminals: list[PinData] = field(default_factory=list)
    # Spec-provided & back-annotated fields:
    net_class: str = ""
    v_range: tuple[float, float] | None = None
    v_fault_max: float | None = None
    powered_when: str = "always"
    ref_plane: str = ""
    parasitics: dict[str, Any] = field(default_factory=dict)

    @property
    def is_gnd(self) -> bool:
        return is_ground(self.name)

    @property
    def is_supply(self) -> bool:
        return not self.is_gnd and any(t.kicad_type.startswith("power") for t in self.terminals)


@dataclass
class Finding:
    check: str      # c1_integrity, c2_interface, ...
    level: str      # VIOLATION, UNCHECKABLE, MISSING, REVIEW, INFO, OK
    scope: str      # block name or "board"
    rule: str       # short rule tag
    text: str


@dataclass
class CheckSummary:
    check: str
    title: str
    verdict: str    # PASS, FAIL, UNCHECKABLE, REVIEW
    findings: list[Finding] = field(default_factory=list)
    coverage: str = ""


class BoardGraph:
    """Canonical bipartite circuit graph built from KiCad XML netlist + board-graph.json spec."""

    def __init__(self, netlist_path: Path, spec: dict[str, Any] | None = None, root: Path | None = None) -> None:
        self.netlist_path = netlist_path
        self.spec = spec or {}
        self.root = root or netlist_path.parent
        self.nodes: dict[str, ComponentNode] = {}
        self.nets: dict[str, NetNode] = {}
        self._short_index: dict[str, list[str]] = defaultdict(list)
        self.blocks: list[dict[str, Any]] = []
        self.supplies: dict[str, dict[str, Any]] = {}
        self.logic_families: dict[str, dict[str, Any]] = dict(BUILTIN_LOGIC_FAMILIES)
        self.ambient_c: tuple[float, float] | None = None
        self.copper_oz: tuple[float, float] = (0.0, 0.0)
        self.assumed: dict[str, None] = {}
        self._load_netlist(netlist_path)
        if spec is not None:
            self._apply_spec(spec)

    def _load_netlist(self, path: Path) -> None:
        if not path.is_file():
            raise Uncheckable(f"netlist file not found: {path}")
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as exc:
            raise Uncheckable(f"malformed XML netlist {path}: {exc}") from exc
        for comp in root.iter("comp"):
            ref = (comp.get("ref") or "").strip()
            if not ref:
                continue
            val = (comp.findtext("value") or "").strip()
            fp = (comp.findtext("footprint") or "").strip()
            sp = comp.find("sheetpath")
            sheet = (sp.get("names") or "/") if sp is not None else "/"
            lib = comp.find("libsource")
            about = f"{lib.get('part', '')} {lib.get('description', '')}".strip() if lib is not None else ""
            self.nodes[ref] = ComponentNode(ref=ref, value=val, footprint=fp, sheet=sheet, about=about)
        for n in root.iter("net"):
            name = (n.get("name") or "").strip()
            if not name:
                raise Uncheckable("netlist contains an unnamed <net>")
            if name in self.nets:
                raise Uncheckable(f"netlist contains duplicate net {name!r}")
            net_node = NetNode(name=name, short_name=short(name))
            for d in n.iter("node"):
                ref = (d.get("ref") or "").strip()
                pin = (d.get("pin") or "").strip()
                fn = (d.get("pinfunction") or "").strip()
                typ = (d.get("pintype") or "").strip()
                if not ref or not pin:
                    continue
                if ref not in self.nodes:
                    self.nodes[ref] = ComponentNode(ref=ref, value="", footprint="", sheet="/", about="")
                pd = PinData(ref=ref, pin=pin, net=name, fn=fn, kicad_type=typ)
                net_node.terminals.append(pd)
                self.nodes[ref].pins[pin] = pd
            self.nets[name] = net_node
            self._short_index[net_node.short_name].append(name)
        if not self.nodes or not any(c.pins for c in self.nodes.values()):
            raise Uncheckable(f"no components/pins in {path} (is this a KiCad XML netlist?)")

    def resolve_net(self, name: str) -> str:
        """Resolve a full or short net name; raises Uncheckable if missing or ambiguous."""
        if name in self.nets:
            return name
        hits = self._short_index.get(name) or self._short_index.get(short(name)) or []
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise Uncheckable(f"net {name!r} is ambiguous ({', '.join(hits[:4])}); use full net path")
        raise Uncheckable(f"net {name!r} is not in the netlist")

    def _apply_spec(self, spec: dict[str, Any]) -> None:
        if not isinstance(spec, dict):
            raise Uncheckable("board-graph.json must be a JSON object")
        unknown_keys = sorted(set(spec) - ALLOWED_TOP_KEYS)
        if unknown_keys:
            raise Uncheckable(f"unknown top-level field(s) (typo?): {', '.join(unknown_keys)}")
        sv = spec.get("schema_version")
        if sv != SCHEMA_VERSION:
            raise Uncheckable(f"schema_version must be {SCHEMA_VERSION} (got {sv!r})")
        if spec.get("ambient_c") is None:
            raise Uncheckable("ambient_c is required (e.g. [-20, 50])")
        lo, hi = parse_range(spec["ambient_c"], "ambient_c")
        if lo < -65 or hi > 175:
            raise Uncheckable(f"ambient_c [{lo:g}, {hi:g}] C is outside physical range [-65, 175] C")
        self.ambient_c = (lo, hi)
        if spec.get("copper_oz") is not None:
            oz = spec["copper_oz"]
            if not isinstance(oz, (list, tuple)) or len(oz) != 2:
                raise Uncheckable("copper_oz must be [outer_oz, inner_oz]")
            o0, o1 = float(oz[0]), float(oz[1])
            if o0 < 0 or o1 < 0:
                raise Uncheckable("copper_oz cannot be negative")
            self.copper_oz = (o0, o1)
        # Custom logic families
        for fname, fdata in (spec.get("logic_families") or {}).items():
            if not isinstance(fdata, dict):
                raise Uncheckable(f"logic_families[{fname!r}] must be an object")
            self.logic_families[fname] = fdata
        # Supplies
        raw_sup = spec.get("supplies")
        if not isinstance(raw_sup, dict) or not raw_sup:
            raise Uncheckable("'supplies' must be a non-empty object mapping input net -> {connector, v_range, ...}")
        for sname, sdata in raw_sup.items():
            if isinstance(sdata, str) or sdata is None:
                self.supplies[sname] = {"connector": sdata}
            elif isinstance(sdata, dict):
                self.supplies[sname] = dict(sdata)
            else:
                raise Uncheckable(f"supplies[{sname!r}] must be an object or connector ref")
        # Blocks
        raw_blocks = spec.get("blocks")
        if not isinstance(raw_blocks, list) or not raw_blocks:
            raise Uncheckable("'blocks' must be a non-empty list")
        self.blocks = raw_blocks
        # Net metadata (validated in detail during C1, but parsed cleanly here where valid)
        for nname, ndata in (spec.get("nets") or {}).items():
            if nname in self.nets:
                key = nname
            else:
                hits = self._short_index.get(nname) or []
                key = hits[0] if len(hits) == 1 else ""
            if not key:
                continue  # C1 reports unknown/ambiguous nets explicitly
            nn = self.nets[key]
            if isinstance(ndata, (list, tuple, int, float)):
                nn.v_range = parse_range(ndata, f"nets[{nname!r}]")
            elif isinstance(ndata, dict):
                nn.net_class = str(ndata.get("class") or "")
                if ndata.get("v_range") is not None:
                    nn.v_range = parse_range(ndata["v_range"], f"nets[{nname!r}].v_range")
                if ndata.get("v_fault_max") is not None:
                    nn.v_fault_max = float(ndata["v_fault_max"])
                if ndata.get("powered_when"):
                    nn.powered_when = str(ndata["powered_when"])
                if ndata.get("ref_plane"):
                    nn.ref_plane = str(ndata["ref_plane"])
                if isinstance(ndata.get("parasitics"), dict):
                    nn.parasitics.update(ndata["parasitics"])
        # Node metadata
        for ref, ndata in (spec.get("nodes") or {}).items():
            if ref not in self.nodes or not isinstance(ndata, dict):
                continue  # C1 reports missing/malformed node entries
            cn = self.nodes[ref]
            cn.kind = str(ndata.get("kind") or "")
            cn.source = str(ndata.get("source") or "").strip()
            cn.limits = dict(ndata.get("limits") or {})
            cn.pin_specs = dict(ndata.get("pin_specs") or {})

    def coil_of(self, block: dict[str, Any]) -> tuple[str, str, str] | None:
        """Find the buck/boost inductor attached to the IC's switch pin: (inductor_ref, sw_net, other_net)."""
        ic = block.get("ic")
        if not ic or ic not in self.nodes:
            return None
        sw = self.nodes[ic].pin_net(r"(SW|LX|PH|PHASE|VSW)\d?")
        if not sw or sw not in self.nets:
            return None
        for t in self.nets[sw].terminals:
            if t.ref != ic and self.nodes[t.ref].is_a("L"):
                others = self.nodes[t.ref].other_nets(sw)
                if others:
                    return t.ref, sw, others[0]
        return None

    def block_members(self, b: dict[str, Any]) -> set[str]:
        """All component refs owned by block b (explicit refs, patterns, sheet filter, auto-attached inductor)."""
        found: set[str] = set()
        for pat in b.get("parts") or []:
            found |= {r for r in self.nodes if fnmatch.fnmatchcase(r, str(pat))}
        if b.get("sheet"):
            sh = str(b["sheet"])
            found |= {r for r, cn in self.nodes.items() if cn.sheet == sh}
        for key in ("ic", "part", "l", "high", "low"):
            if b.get(key):
                found.add(str(b[key]))
        for key in ("high_fets", "low_fets"):
            for r in b.get(key) or []:
                found.add(str(r))
        if b.get("type") in ("buck", "boost") and (hit := self.coil_of(b)):
            found.add(hit[0])
        return found


# ---------------------------------------------------------------------------
# C1: Schema, Netlist Agreement, Datasheet Provenance & Fail-Closed Coverage
# ---------------------------------------------------------------------------

def check_c1_integrity(
    g: BoardGraph,
    target_block: str | None = None,
    has_board: bool = False,
) -> CheckSummary:
    findings: list[Finding] = []
    add = lambda lv, sc, rule, txt: findings.append(Finding("c1_integrity", lv, sc, rule, txt))

    # 1. Validate block structure, uniqueness, stages, and references
    seen_names: set[str] = set()
    selected_blocks: list[dict[str, Any]] = []
    for i, b in enumerate(g.blocks):
        if not isinstance(b, dict):
            add("UNCHECKABLE", "board", "block-schema", f"blocks[{i}] is not an object")
            continue
        name = str(b.get("name") or "").strip()
        if not name:
            add("UNCHECKABLE", "board", "block-schema", f"blocks[{i}] has no name")
            continue
        if name in seen_names:
            add("VIOLATION", name, "duplicate-block", f"block name {name!r} is defined more than once")
        seen_names.add(name)
        btype = b.get("type")
        if btype not in VALID_BLOCK_TYPES:
            add("UNCHECKABLE", name, "block-type", f"unknown block type {btype!r}; valid: {', '.join(VALID_BLOCK_TYPES)}")
            continue
        stage = b.get("stage", "schematic")
        if stage not in VALID_STAGES:
            add("UNCHECKABLE", name, "block-stage", f"unknown stage {stage!r}; valid: {', '.join(VALID_STAGES)}")
        elif stage in ("layout_locked", "verified") and not has_board:
            add("UNCHECKABLE", name, "stage-board", f"stage is {stage!r} but no --board .kicad_pcb was supplied to verify layout")
        if target_block is None or name == target_block:
            selected_blocks.append(b)

    if target_block is not None and not selected_blocks:
        add("UNCHECKABLE", "board", "block-filter", f"--block {target_block!r} not found in blocks")
        return _summarize("c1_integrity", "C1 Integrity, Agreement & Coverage", findings, "0 blocks matched")

    # 2. Validate raw spec 'nodes' and 'nets' keys against the real netlist
    for ref, ndata in (g.spec.get("nodes") or {}).items():
        if ref not in g.nodes:
            add("VIOLATION", "board", "ghost-node", f"nodes.{ref} does not exist in netlist.xml")
            continue
        if not isinstance(ndata, dict):
            add("UNCHECKABLE", "board", "node-schema", f"nodes.{ref} must be an object")
            continue
        kind = ndata.get("kind")
        if kind and kind not in VALID_NODE_KINDS:
            add("UNCHECKABLE", "board", "node-kind", f"nodes.{ref}.kind={kind!r} is not valid")
        limits = ndata.get("limits") or {}
        if not isinstance(limits, dict):
            add("UNCHECKABLE", "board", "node-limits", f"nodes.{ref}.limits must be an object")
            continue
        if limits and not str(ndata.get("source") or "").strip():
            add("UNCHECKABLE", "board", "missing-source", f"nodes.{ref} defines limits without a datasheet 'source'")
        # Zero/negative/reversed limits would silently hide violations
        for lk, lv in limits.items():
            if lv is None or isinstance(lv, bool):
                continue
            try:
                lo, hi = parse_range(lv, f"{ref}.limits.{lk}")
            except Uncheckable as exc:
                add("UNCHECKABLE", "board", "bad-limit", str(exc))
                continue
            if lk in POSITIVE_LIMIT_KEYS and lo <= 0:
                add("UNCHECKABLE", "board", "nonpositive-limit", f"{ref}.limits.{lk} must be > 0 (got {lv!r})")
        for lo_k, hi_k in (("vin_min", "vin_max"), ("ilim_min", "ilim_max")):
            if limits.get(lo_k) is not None and limits.get(hi_k) is not None:
                try:
                    if parse_range(limits[lo_k])[1] > parse_range(limits[hi_k])[0]:
                        add("UNCHECKABLE", "board", "inverted-limits", f"{ref}.limits.{lo_k} > {hi_k}")
                except Uncheckable:
                    pass
        # Cross-check stated limits against schematic component value text
        cn = g.nodes[ref]
        vtxt = cn.value.replace(",", ".")
        for unit, keys in (("A", ("isat_a", "irms_a", "i_max_a")), ("V", ("vrwm",))):
            if m := re.search(rf"(?<![\w.])(\d+(?:\.\d+)?)\s*{unit}(?![A-Za-z])", vtxt):
                sch_num = float(m[1])
                for k in keys:
                    if limits.get(k) is not None and not isinstance(limits[k], bool):
                        try:
                            val = parse_range(limits[k])[1]
                        except Uncheckable:
                            continue
                        if val > 1.05 * sch_num:
                            add("VIOLATION", "board", "value-contradiction",
                                f"{ref}: limits.{k}={val:g} {unit} exceeds schematic value '{cn.value}'")
        if limits.get("c_eff_uf") is not None and cn.is_a("C"):
            nom = parse_si(cn.value, "F")
            if nom and float(limits["c_eff_uf"]) * 1e-6 > 1.2 * nom:
                add("VIOLATION", "board", "value-contradiction",
                    f"{ref}: c_eff_uf={limits['c_eff_uf']:g} uF is higher than nominal '{cn.value}'")
        # Pin specs must reference actual pins or pin functions of this component
        pin_fns = {p.fn for p in cn.pins.values() if p.fn}
        for pkey in (ndata.get("pin_specs") or {}):
            if pkey not in cn.pins and pkey not in pin_fns and not any(re.fullmatch(pkey, fn, re.I) for fn in pin_fns):
                add("VIOLATION", "board", "ghost-pin", f"nodes.{ref}.pin_specs.{pkey!r} matches no pin on {ref} in netlist")

    for nname, ndata in (g.spec.get("nets") or {}).items():
        try:
            g.resolve_net(nname)
        except Uncheckable as exc:
            add("VIOLATION", "board", "ghost-net", f"nets.{nname!r}: {exc}")

    for sname, sdata in g.supplies.items():
        try:
            snet = g.resolve_net(sname)
        except Uncheckable as exc:
            add("VIOLATION", "board", "ghost-supply", f"supplies.{sname!r}: {exc}")
            continue
        conn = sdata.get("connector")
        if conn:
            if conn not in g.nodes:
                add("VIOLATION", "board", "ghost-supply-conn", f"supplies.{sname!r} names connector {conn!r} which is not in netlist")
            elif not g.nodes[conn].pins_on(snet):
                add("VIOLATION", "board", "supply-wiring", f"supplies.{sname!r}: connector {conn} has no pin on {short(snet)}")
        if sdata.get("v_range") is not None:
            try:
                lo, hi = parse_range(sdata["v_range"], f"supplies.{sname}.v_range")
                if g.nets[snet].v_range is None:
                    g.nets[snet].v_range = (lo, hi)
                elif abs(g.nets[snet].v_range[0] - lo) > 1e-3 or abs(g.nets[snet].v_range[1] - hi) > 1e-3:
                    add("VIOLATION", "board", "supply-range-mismatch",
                        f"supplies.{sname}.v_range {list((lo, hi))} contradicts nets.{sname} {list(g.nets[snet].v_range)}")
            except Uncheckable as exc:
                add("UNCHECKABLE", "board", "bad-supply-range", str(exc))

    # 3. Block-level wiring, pin agreement, and required datasheet presence
    req_fields = {
        "buck": ("ic", "in", "out"),
        "boost": ("ic", "in", "out"),
        "linear": ("ic", "in", "out"),
        "series": ("part", "in", "out"),
        "switch": ("part", "in"),
        "clamp": ("part", "in"),
        "half_bridge": ("high", "low", "in"),
        "three_phase_bridge": ("high_fets", "low_fets", "in"),
        "filter": ("l", "in", "out"),
        "load": ("in",),
    }

    for b in selected_blocks:
        name, btype = b["name"], b["type"]
        for fld in req_fields.get(btype, ()):
            if not b.get(fld):
                add("UNCHECKABLE", name, "block-field", f"required field {fld!r} is missing for type {btype!r}")
        if btype == "three_phase_bridge":
            for k in ("high_fets", "low_fets"):
                fets = b.get(k) or []
                if fets and len(fets) != 3:
                    add("UNCHECKABLE", name, "bridge-count", f"{k} must list exactly 3 FETs (got {len(fets)})")
        # Verify referenced parts exist
        part_refs = [str(b[k]) for k in ("ic", "part", "l", "high", "low") if b.get(k)]
        for k in ("high_fets", "low_fets"):
            part_refs += [str(r) for r in (b.get(k) or [])]
        for r in part_refs:
            if r not in g.nodes:
                add("VIOLATION", name, "ghost-part", f"block references {r!r} which is not in the netlist")
        # Verify nets & port declarations
        for side in ("in", "out"):
            if b.get(side):
                try:
                    g.resolve_net(str(b[side]))
                except Uncheckable as exc:
                    add("VIOLATION", name, "ghost-net", f"field '{side}': {exc}")
        for idx, port in enumerate(b.get("ports") or []):
            if not isinstance(port, dict) or not port.get("net"):
                add("UNCHECKABLE", name, "port-schema", f"ports[{idx}] must be an object with 'net'")
                continue
            try:
                g.resolve_net(str(port["net"]))
            except Uncheckable as exc:
                add("VIOLATION", name, "ghost-port-net", f"ports[{idx}]: {exc}")
            if port.get("dir") not in ("in", "out", "bidir"):
                add("UNCHECKABLE", name, "port-dir", f"ports[{idx}] ({port['net']}): dir must be in/out/bidir")
            if port.get("v_range") is not None:
                try:
                    parse_range(port["v_range"], f"{name}.ports[{idx}].v_range")
                except Uncheckable as exc:
                    add("UNCHECKABLE", name, "port-range", str(exc))

        # Schematic pin agreement for primary component
        prim = b.get("ic") or b.get("part") or b.get("l")
        if prim and prim in g.nodes and btype not in ("clamp", "other", "load", "half_bridge", "three_phase_bridge"):
            cn = g.nodes[prim]
            pin_nets = {p.net for p in cn.pins.values()}
            if btype == "switch" and b.get("low_side"):
                # Low-side switch connects to the load net (drain) and GND/shunt (source), not directly to the high-side rail
                ends = []
                if not any(is_ground(n) or "SONT" in short(n).upper() or "SHUNT" in short(n).upper() or "SENSE" in short(n).upper() for n in pin_nets):
                    # Also accept any source pin connected via a small sense resistor (< 1 ohm) to GND
                    has_shunt = any(
                        g.nodes[t.ref].is_a("R") and (rv := ohms(g.nodes[t.ref].value)) is not None and rv < 1.0
                        and any(is_ground(x) for x in g.nodes[t.ref].other_nets(pn))
                        for pn in pin_nets for t in g.nets[pn].terminals
                    )
                    if not has_shunt:
                        add("REVIEW", name, "low-side-return", f"low-side switch {prim} has no GND or <1 ohm shunt return on its pins")
            else:
                ends = [("in", b.get("in"))] + ([("out", b.get("out"))] if b.get("out") and btype not in ("buck", "boost") else [])
            for side, nname in ends:
                if not nname:
                    continue
                try:
                    rnet = g.resolve_net(str(nname))
                except Uncheckable:
                    continue
                if rnet not in pin_nets:
                    others = sorted({short(n) for n in pin_nets if not is_ground(n)})[:6]
                    add("VIOLATION", name, "wiring-mismatch",
                        f"{prim} has no pin on {short(rnet)} (claimed as '{side}'); pins are on {', '.join(others)}")
                # Named supply pin cannot be hidden by an enable pin on the same net
                pat = r"P?V?IN\d?|PVIN" if side == "in" else r"V?OUT\d?"
                named = {p.net for p in cn.pins.values() if re.fullmatch(pat, p.fn, re.I)}
                if named and rnet not in named and rnet in pin_nets:
                    add("VIOLATION", name, "wiring-pin-role",
                        f"{prim} {side}put pin is on {', '.join(sorted(short(x) for x in named))}, not {short(rnet)}")
            # Active-high EN/SHDN tied directly to GND keeps the rail permanently off
            if btype in ("buck", "boost", "linear", "series"):
                for p in cn.pins.values():
                    if re.fullmatch(r"(EN|ENABLE|ON|SHDN|RUN|CE)\d?(/.*)?", p.fn, re.I) and is_ground(p.net):
                        add("VIOLATION", name, "enable-grounded",
                            f"{prim} pin {p.pin} ({p.fn}) is tied to GND: output stays disabled (prefix with ~{{}} if active-low)")
        # Buck/boost inductor must reach stated output net
        if btype == "buck" and b.get("ic") in g.nodes and b.get("out"):
            hit = g.coil_of(b)
            if not hit:
                add("VIOLATION", name, "missing-inductor", f"no inductor found on switch pin of {b['ic']}")
            else:
                try:
                    out_net = g.resolve_net(str(b["out"]))
                    if hit[2] != out_net:
                        add("VIOLATION", name, "inductor-output", f"{hit[0]} terminates on {short(hit[2])}, not {short(out_net)}")
                except Uncheckable:
                    pass

        # Required datasheet limits & provenance check per block
        check_pairs: list[tuple[str, str]] = []
        if btype in ("buck", "boost", "linear") and b.get("ic"):
            check_pairs.append((b["ic"], btype))
            if btype == "buck" and (hit := g.coil_of(b)):
                check_pairs.append((hit[0], "inductor"))
        elif btype in ("series", "switch", "clamp") and b.get("part"):
            check_pairs.append((b["part"], btype))
        elif btype == "filter" and b.get("l"):
            check_pairs.append((b["l"], "filter"))
        elif btype == "half_bridge":
            for k in ("high", "low"):
                if b.get(k):
                    check_pairs.append((b[k], "half_bridge"))
        elif btype == "three_phase_bridge":
            for r in (b.get("high_fets") or []) + (b.get("low_fets") or []):
                check_pairs.append((r, "three_phase_bridge"))
        for ref, role in dict.fromkeys(check_pairs):
            if ref not in g.nodes:
                continue
            cn = g.nodes[ref]
            has_rth_chain = cn.limits.get("rth_jc") is not None and cn.limits.get("rth_sa") is not None
            lack = [k for k in BLOCK_LIMIT_NEEDS[role] if cn.limits.get(k) is None and not (k == "rth_ja" and has_rth_chain)]
            if not cn.source:
                lack.append("source")
            if lack:
                add("MISSING", name, "missing-limits", f"{ref} ({cn.value}): missing {', '.join(lack)}")

    # 4. Whole-board coverage (skipped only when auditing a single standalone block)
    if target_block is None:
        owners: dict[str, list[str]] = defaultdict(list)
        rails: set[str] = set()
        makers: set[str] = set()
        for sname in g.supplies:
            try:
                snet = g.resolve_net(sname)
                rails.add(snet)
                makers.add(snet)
            except Uncheckable:
                pass
        for b in g.blocks:
            for ref in g.block_members(b):
                owners[ref].append(b["name"])
            for side in ("in", "out"):
                if b.get(side):
                    try:
                        rn = g.resolve_net(str(b[side]))
                        rails.add(rn)
                        if side == "out":
                            makers.add(rn)
                    except Uncheckable:
                        pass
            if b.get("type") in ("buck", "boost") and (hit := g.coil_of(b)):
                rails.add(hit[1])

        active = [r for r in sorted(g.nodes) if ACTIVE_REF_RE.match(r)]
        active += [
            r for r in sorted(g.nodes)
            if RAIL_TOUCH_REF_RE.match(r) and r not in active
            and any(p.net in rails and not is_ground(p.net) for p in g.nodes[r].pins.values())
        ]
        orphans = [r for r in active if r not in owners]
        if orphans:
            sample = ", ".join(f"{r} ({g.nodes[r].value})" for r in orphans[:10])
            more = f" ... (+{len(orphans) - 10} more)" if len(orphans) > 10 else ""
            add("MISSING", "board", "unowned-parts", f"{len(orphans)} active/power part(s) belong to no block: {sample}{more}")
        dup_owners = [f"{r} ({' + '.join(dict.fromkeys(owners[r]))})" for r in active if len(set(owners[r])) > 1 and not g.nodes[r].is_a("U")]
        if dup_owners:
            add("REVIEW", "board", "duplicate-owner", f"non-IC part(s) owned by multiple blocks: {', '.join(dup_owners[:8])}")

        # Unfed input rails (no block outputs them and not in supplies)
        unfed = set()
        for b in g.blocks:
            if b.get("in"):
                try:
                    rn = g.resolve_net(str(b["in"]))
                    if rn not in makers and not is_ground(rn):
                        unfed.add(short(rn))
                except Uncheckable:
                    pass
        if unfed:
            add("MISSING", "board", "orphan-rail", f"no block or supply feeds: {', '.join(sorted(unfed))}")

        # Multi-rail ICs must be counted on every power rail they draw from
        counted = set()
        idle = {r for b in g.blocks if b.get("type") == "other" for r in g.block_members(b)}
        for b in g.blocks:
            for side in ("in", "out"):
                if b.get(side):
                    try:
                        rn = g.resolve_net(str(b[side]))
                        for r in g.block_members(b):
                            counted.add((r, rn))
                    except Uncheckable:
                        pass
        lost_by_rail: dict[str, list[str]] = defaultdict(list)
        for r in active:
            if r in idle:
                continue
            for p in g.nodes[r].pins.values():
                if p.kicad_type.startswith("power_in") and p.net in rails and not is_ground(p.net):
                    if (r, p.net) not in counted and r not in lost_by_rail[p.net]:
                        lost_by_rail[p.net].append(r)
        for rn, refs in sorted(lost_by_rail.items()):
            add("MISSING", "board", "uncounted-rail-load",
                f"power_in of {', '.join(refs[:8])} on {short(rn)} is not owned by any block on that rail")

        cov = f"{len(active) - len(orphans)}/{len(active)} active/power parts owned across {len(g.blocks)} blocks"
    else:
        cov = f"standalone block '{target_block}' (whole-board coverage NOT checked)"

    return _summarize("c1_integrity", "C1 Integrity, Agreement & Coverage", findings, cov)


def _summarize(check: str, title: str, findings: list[Finding], coverage: str) -> CheckSummary:
    levels = {f.level for f in findings}
    if "VIOLATION" in levels:
        verdict = "FAIL"
    elif "UNCHECKABLE" in levels or "MISSING" in levels:
        verdict = "UNCHECKABLE"
    elif "REVIEW" in levels:
        verdict = "REVIEW"
    else:
        verdict = "PASS"
    return CheckSummary(check=check, title=title, verdict=verdict, findings=findings, coverage=coverage)


# ---------------------------------------------------------------------------
# Draft & Migration commands
# ---------------------------------------------------------------------------

def _blank_limits(role: str) -> dict[str, Any]:
    return {k: None for k in BLOCK_LIMIT_NEEDS[role]}


def cmd_draft(args: argparse.Namespace) -> int:
    net_path = Path(args.netlist)
    out_path = Path(args.out)
    if out_path.exists() and not args.force:
        raise Uncheckable(f"{out_path} exists; use --force to overwrite")
    g = BoardGraph(net_path)
    nodes_spec: dict[str, Any] = {}
    blocks: list[dict[str, Any]] = []
    nets_spec: dict[str, Any] = {}
    taken: set[str] = set()

    # 1. Detect buck and linear regulators
    for ref in sorted(g.nodes):
        cn = g.nodes[ref]
        if not cn.is_a("U"):
            continue
        vin = cn.pin_net(r"P?V?IN\d?|PVIN|VCC") or ""
        hit = g.coil_of({"type": "buck", "ic": ref})
        vout = cn.pin_net(r"V?OUT\d?|VO")
        if hit and vin and not is_ground(hit[2]):
            in_s, out_s = short(vin), short(hit[2])
            blocks.append({
                "name": f"{ref} {cn.value}", "type": "buck", "stage": "schematic",
                "ic": ref, "in": in_s, "out": out_s, "sheet": cn.sheet,
                "ports": [{"net": in_s, "dir": "in", "v_range": None}, {"net": out_s, "dir": "out", "v_range": None}],
            })
            nodes_spec[ref] = {"kind": "regulator_buck", "source": "", "limits": {**_blank_limits("buck"), "vref": None}, "pin_specs": {}}
            nodes_spec[hit[0]] = {"kind": "inductor", "source": "", "limits": _blank_limits("inductor"), "pin_specs": {}}
            taken |= {ref, hit[0]}
            nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})
            nets_spec.setdefault(out_s, {"class": "power_rail", "v_range": None})
        elif vout and vin and vin != vout and re.search(r"regul|LDO|linear", cn.about, re.I):
            in_s, out_s = short(vin), short(vout)
            blocks.append({
                "name": f"{ref} {cn.value}", "type": "linear", "stage": "schematic",
                "ic": ref, "in": in_s, "out": out_s, "sheet": cn.sheet,
                "ports": [{"net": in_s, "dir": "in", "v_range": None}, {"net": out_s, "dir": "out", "v_range": None}],
            })
            nodes_spec[ref] = {"kind": "regulator_linear", "source": "", "limits": _blank_limits("linear"), "pin_specs": {}}
            taken.add(ref)
            nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})
            nets_spec.setdefault(out_s, {"class": "power_rail", "v_range": None})

    # 2. Detect fuses (series)
    for ref in sorted(g.nodes):
        cn = g.nodes[ref]
        if cn.is_a("F") and len(cn.pins) == 2:
            a, b = (p.net for p in cn.pins.values())
            if short(a) in {blk["in"] for blk in blocks if blk.get("type") != "series"}:
                a, b = b, a
            in_s, out_s = short(a), short(b)
            blocks.append({"name": f"{ref} fuse", "type": "series", "stage": "schematic", "part": ref, "in": in_s, "out": out_s, "sheet": cn.sheet})
            nodes_spec[ref] = {"kind": "fuse", "source": "", "limits": {**_blank_limits("series"), "r_mohm": None, "p_max_w": None}, "pin_specs": {}}
            taken.add(ref)
            nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})
            nets_spec.setdefault(out_s, {"class": "power_rail", "v_range": None})

    # 3. Detect TVS clamps on known rails
    for ref in sorted(g.nodes):
        cn = g.nodes[ref]
        if cn.is_a("D") and re.search(r"SMAJ|SMBJ|SMCJ|SMDJ|SMF|TVS|P6SMB|P4SMA", f"{cn.value} {cn.about}", re.I):
            pin_nets = [p.net for p in cn.pins.values()]
            non_gnd = [n for n in pin_nets if not is_ground(n)]
            if len(non_gnd) == 1:
                in_s = short(non_gnd[0])
                blocks.append({"name": f"{ref} {cn.value}", "type": "clamp", "stage": "schematic", "part": ref, "in": in_s, "protects": [], "sheet": cn.sheet})
                nodes_spec[ref] = {"kind": "tvs", "source": "", "limits": _blank_limits("clamp"), "pin_specs": {}}
                taken.add(ref)
                nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})

    # 4. Group remaining power_in ICs by supply rail
    for rail in sorted(nets_spec):
        try:
            rnet = g.resolve_net(rail)
        except Uncheckable:
            continue
        users = sorted({t.ref for t in g.nets[rnet].terminals if t.kicad_type.startswith("power_in") and t.ref not in taken and g.nodes[t.ref].is_a("U")})
        if users:
            blocks.append({"name": f"loads on {rail}", "type": "load", "stage": "schematic", "in": rail, "parts": users, "current_a": None, "source": ""})
            taken |= set(users)

    # 5. Summarize remaining active parts grouped by KiCad sheet (if hierarchical)
    remaining = sorted(r for r in g.nodes if ACTIVE_REF_RE.match(r) and r not in taken)
    by_sheet: dict[str, list[str]] = defaultdict(list)
    for r in remaining:
        by_sheet[g.nodes[r].sheet].append(r)

    spec = {
        "schema_version": SCHEMA_VERSION,
        "board": net_path.stem,
        "ambient_c": None,
        "copper_oz": [1.0, 0.5],
        "supplies": {},
        "nets": nets_spec,
        "nodes": nodes_spec,
        "blocks": blocks,
        "fmea_targets": [],
        "accepted_assumptions": [],
        "evidence": {},
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"DRAFT: {len(g.nodes)} components, {len(g.nets)} nets -> {len(blocks)} blocks, {len(nodes_spec)} nodes to fill -> {out_path}")
    if remaining:
        summary = ", ".join(f"{sh}: {len(rs)}" for sh, rs in sorted(by_sheet.items()))
        print(f"UNPLACED active parts ({len(remaining)}): {summary}")
        print(f"  sample: {', '.join(remaining[:18])}{' ...' if len(remaining) > 18 else ''}")
    print("Fill ambient_c, supplies, net v_range, node datasheet limits + source, and add blocks for unplaced parts before running check.")
    return 0


def cmd_import_blocks(args: argparse.Namespace) -> int:
    """Convert an existing block_check.py blocks.json into board-graph.json format losslessly."""
    src_path = Path(args.blocks_json)
    out_path = Path(args.out)
    if out_path.exists() and not args.force:
        raise Uncheckable(f"{out_path} exists; use --force to overwrite")
    old = json.loads(src_path.read_text(encoding="utf-8"))
    if not isinstance(old, dict) or not isinstance(old.get("blocks"), list):
        raise Uncheckable(f"{src_path} is not a valid blocks.json")
    g = BoardGraph(Path(args.netlist))

    # Map old parts -> nodes with kind + source + limits
    kind_by_ref: dict[str, str] = {}
    for b in old["blocks"]:
        bt = b.get("type", "")
        if bt == "buck" and b.get("ic"):
            kind_by_ref[b["ic"]] = "regulator_buck"
            if hit := g.coil_of(b):
                kind_by_ref[hit[0]] = "inductor"
        elif bt == "linear" and b.get("ic"):
            kind_by_ref[b["ic"]] = "regulator_linear"
        elif bt == "series" and b.get("part"):
            r = b["part"]
            kind_by_ref[r] = "fuse" if r.startswith("F") else "diode" if r.startswith("D") else "ic"
        elif bt == "clamp" and b.get("part"):
            kind_by_ref[b["part"]] = "tvs"
        elif bt in ("switch", "half_bridge"):
            for k in ("part", "high", "low"):
                if b.get(k):
                    kind_by_ref[b[k]] = "mosfet_n"
        elif bt == "filter" and b.get("l"):
            kind_by_ref[b["l"]] = "inductor"

    nodes_spec: dict[str, Any] = {}
    for ref, pdata in (old.get("parts") or {}).items():
        if not isinstance(pdata, dict):
            continue
        src = str(pdata.get("source") or "").strip()
        limits = {k: v for k, v in pdata.items() if k != "source"}
        nodes_spec[ref] = {"kind": kind_by_ref.get(ref, "other"), "source": src, "limits": limits, "pin_specs": {}}

    nets_spec: dict[str, Any] = {}
    for nname, vr in (old.get("nets") or {}).items():
        nets_spec[nname] = {"class": "power_rail", "v_range": vr, "powered_when": "always"}

    supplies: dict[str, Any] = {}
    for sname, conn in (old.get("supplies") or {}).items():
        entry: dict[str, Any] = {"connector": conn}
        if sname in (old.get("nets") or {}):
            entry["v_range"] = old["nets"][sname]
        supplies[sname] = entry

    new_blocks: list[dict[str, Any]] = []
    for b in old["blocks"]:
        nb = dict(b)
        nb.setdefault("stage", "schematic")
        ports = []
        if nb.get("in"):
            ports.append({"net": nb["in"], "dir": "in", "v_range": (old.get("nets") or {}).get(nb["in"])})
        if nb.get("out"):
            p = {"net": nb["out"], "dir": "out", "v_range": (old.get("nets") or {}).get(nb["out"])}
            if nb.get("ripple_max_mv") is not None:
                p["ripple_max_mv"] = nb["ripple_max_mv"]
            ports.append(p)
        if ports:
            nb.setdefault("ports", ports)
        new_blocks.append(nb)

    spec = {
        "schema_version": SCHEMA_VERSION,
        "board": Path(args.netlist).stem,
        "ambient_c": old.get("ambient_c"),
        "copper_oz": old.get("copper_oz", [1.0, 0.5]),
        "supplies": supplies,
        "nets": nets_spec,
        "nodes": nodes_spec,
        "blocks": new_blocks,
        "fmea_targets": [],
        "accepted_assumptions": old.get("accepted_assumptions", []),
        "evidence": old.get("evidence", {}),
    }
    if old.get("enclosure_c_per_w") is not None:
        spec["enclosure_c_per_w"] = old["enclosure_c_per_w"]
    if old.get("trace_rise_c") is not None:
        spec["trace_rise_c"] = old["trace_rise_c"]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"IMPORTED {src_path} -> {out_path} ({len(new_blocks)} blocks, {len(nodes_spec)} nodes, {len(nets_spec)} nets)")
    return 0


# ---------------------------------------------------------------------------
# Check Runner
# ---------------------------------------------------------------------------

from bg_checks import check_c2_interface, check_c3_kcl_solver, check_c4_stress
from bg_physics import check_c5_dynamics_spice, check_c6_electro_thermal
from bg_postlayout import check_c7_pcb_and_fmea

AVAILABLE_CHECKS = {
    "c1": "c1_integrity",
    "c2": "c2_interface",
    "c3": "c3_kcl_solver",
    "c4": "c4_stress",
    "c5": "c5_dynamics_spice",
    "c6": "c6_electro_thermal",
    "c7": "c7_pcb_and_fmea",
}


def cmd_check(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec)
    if not spec_path.is_file():
        raise Uncheckable(f"graph spec file not found: {spec_path}")
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Uncheckable(f"cannot read JSON spec {spec_path}: {exc}") from exc

    g = BoardGraph(Path(args.netlist), spec=spec, root=Path(args.root) if args.root else spec_path.parent)

    requested = [c.strip().lower() for c in args.checks.split(",") if c.strip()] if args.checks else list(AVAILABLE_CHECKS)
    bad_checks = [c for c in requested if c not in AVAILABLE_CHECKS]
    if bad_checks:
        raise Uncheckable(f"unknown check(s): {', '.join(bad_checks)}; available: {', '.join(AVAILABLE_CHECKS)}")

    summaries: list[CheckSummary] = []
    if "c1" in requested:
        summaries.append(check_c1_integrity(g, target_block=args.block, has_board=bool(args.board)))
    if "c2" in requested:
        summaries.append(check_c2_interface(g, target_block=args.block))
    if "c3" in requested:
        summaries.append(check_c3_kcl_solver(g, target_block=args.block))
    if "c4" in requested:
        if not getattr(g, "solution", None) and "c3" not in requested:
            check_c3_kcl_solver(g, target_block=args.block)
        summaries.append(check_c4_stress(g, target_block=args.block))
    if "c5" in requested:
        if not getattr(g, "solution", None) and "c3" not in requested:
            check_c3_kcl_solver(g, target_block=args.block)
        summaries.append(check_c5_dynamics_spice(g, target_block=args.block, allow_no_spice=args.allow_no_spice))
    if "c6" in requested:
        summaries.append(check_c6_electro_thermal(g, target_block=args.block))
    if "c7" in requested:
        if not getattr(g, "solution", None) and "c3" not in requested:
            check_c3_kcl_solver(g, target_block=args.block)
        summaries.append(check_c7_pcb_and_fmea(g, board_path=args.board, target_block=args.block))

    # Print structured report
    for s in summaries:
        print(f"[{s.verdict:<11}] {s.title} | {s.coverage}")
        for f in s.findings:
            print(f"  {f.level:<11} [{f.rule}] ({f.scope}) {f.text}")

    verdicts = {s.verdict for s in summaries}
    if "FAIL" in verdicts:
        rc = 1
    elif "UNCHECKABLE" in verdicts:
        rc = 2
    elif args.strict and "REVIEW" in verdicts:
        rc = 2
    else:
        rc = 0

    counts = {lv: sum(f.level == lv for s in summaries for f in s.findings)
              for lv in ("VIOLATION", "UNCHECKABLE", "MISSING", "REVIEW")}
    print(f"GRAPH VERDICT (rc={rc}): {len(summaries)} check(s) | "
          f"violations={counts['VIOLATION']} | uncheckable={counts['UNCHECKABLE']} | "
          f"missing={counts['MISSING']} | review={counts['REVIEW']}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "verdict": rc,
            "scope": args.block or "whole_board",
            "checks": [
                {
                    "check": s.check, "title": s.title, "verdict": s.verdict, "coverage": s.coverage,
                    "findings": [{"level": f.level, "scope": f.scope, "rule": f.rule, "text": f.text} for f in s.findings],
                }
                for s in summaries
            ],
        }
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return rc


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    p_d = sub.add_parser("draft", help="Generate a skeleton board-graph.json from a KiCad XML netlist")
    p_d.add_argument("netlist")
    p_d.add_argument("--out", required=True)
    p_d.add_argument("--force", action="store_true")
    p_d.set_defaults(func=cmd_draft)

    p_i = sub.add_parser("import-blocks", help="Migrate an existing blocks.json to board-graph.json")
    p_i.add_argument("blocks_json")
    p_i.add_argument("netlist")
    p_i.add_argument("--out", required=True)
    p_i.add_argument("--force", action="store_true")
    p_i.set_defaults(func=cmd_import_blocks)

    p_c = sub.add_parser("check", help="Run graph checks on a board-graph.json + KiCad XML netlist")
    p_c.add_argument("spec")
    p_c.add_argument("netlist")
    p_c.add_argument("--board", help="Optional .kicad_pcb for layout/parasitic verification")
    p_c.add_argument("--block", help="Audit only one named block standalone before whole-board integration")
    p_c.add_argument("--checks", default="", help="Comma-separated check IDs (default: all implemented)")
    p_c.add_argument("--root", help="Project root for evidence files")
    p_c.add_argument("--strict", action="store_true", help="Treat REVIEW findings as rc=2")
    p_c.add_argument("--allow-no-spice", action="store_true", help="Downgrade missing libngspice from UNCHECKABLE to REVIEW")
    p_c.add_argument("--out", help="Write JSON report")
    p_c.set_defaults(func=cmd_check)

    args = ap.parse_args()
    try:
        return args.func(args)
    except (Uncheckable, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"UNCHECKABLE: {exc if isinstance(exc, (Uncheckable, OSError)) else repr(exc)}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
