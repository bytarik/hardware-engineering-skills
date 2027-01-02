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
import difflib
import fnmatch
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from bg_buckboost import COIL_TYPES, buck_boost_legs, chip_role, guess_rails, transistors, wiring_faults
from netlist_rules import GROUND, Netlist, Uncheckable, _xml_flag, array_parts, fet_type, is_ground, ohms, part_kind, plain_name, read_xml, short

SCHEMA_VERSION = 1

VALID_STAGES = ("schematic", "layout_locked", "verified")
VALID_BLOCK_TYPES = (
    "buck", "boost", "buck_boost", "linear", "series", "switch",
    "half_bridge", "three_phase_bridge", "filter", "clamp",
    "load", "led", "mcu", "interface", "sensor", "analog", "other",
)
VALID_NODE_KINDS = (
    "ic", "regulator_buck", "regulator_boost", "regulator_buck_boost", "regulator_linear",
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
    "buck_boost": ("vin_min", "vin_max", "ilim_min", "fsw_khz", "tj_max", "rth_ja"),
    "buck_boost_chip": ("vin_min", "vin_max", "iout_max", "ilim_min", "fsw_khz", "rds_hs_mohm", "rds_ls_mohm", "tj_max", "rth_ja"),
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
    "rds_hot_mohm", "tj_max", "rth_ja", "rth_jc", "isat_a", "irms_a",
    "dcr_mohm", "vdo_v", "i_max_a", "p_max_w", "vds_max", "vgs_max", "vrwm", "vc_max",
    "v_abs_max", "r_mohm", "c_eff_uf", "t_ss_ms", "i2t_a2s", "ta_max", "vgs_th", "vcp_boost_v",
}

ALLOWED_TOP_KEYS = {
    "schema_version", "board", "ambient_c", "copper_oz", "enclosure_c_per_w",
    "trace_rise_c", "r_tol", "grounds", "supplies", "logic_families", "nets", "nodes", "blocks",
    "formulas", "fmea_targets", "accepted_assumptions", "evidence", "not_applicable", "single_fault_required",
}

# Every field a check reads. A field that is not listed here would be ignored, so it is reported instead of accepted.
KNOWN_FIELDS: dict[str, set[str]] = {
    "node": set("kind source limits pin_specs i2c_addr".split()),
    "limits": set().union(*BLOCK_LIMIT_NEEDS.values()) | POSITIVE_LIMIT_KEYS | set(
        "efficiency iq_ma rds_is_hot rds_alpha rds_ref_c t_sw_ns c_sw_pf diode_vf_v cmos_pass tol vref ven_rise_v ton_min_ns "
        "toff_min_ns vf_v vsd_v t_dead_ns qrr_nc coss_pf rth_cs rth_sa i_rms_max_a esr_mohm i2t_max_a2s life_hours t_rated_c i_rms_a "
        "self_heat_c min_life_hours f_foldback vsw_max v_ovp_max c_out_min_uf io_v t_edge_ns i_peak_max_a qsw_nc v_plateau_v i_max_from_r internal_load_pf freq_mhz cl_pf c_stray_pf esr_ohm c0_pf gm_ma_v vpp dl_max_uw vz_v".split()),
    "pin_specs": set("role logic domain domain_plus_v v_abs_min v_abs_max five_v_tolerant clamp_max_ma c_in_pf max_rise_ns "
                     "r_in_ohm r_source_ohm internal_pull_up external_pull_up strap trip_v trips".split()),
    "net": set("class v_range powered_when parasitics c_bus_pf clearance_min_mm rides reset".split()),
    "logic_families": set("vdd vil_max vih_min vol_max voh_min open_drain".split()),
    "supply": set("connector v_range i_max_a source".split()),
    "port": set("net dir v_range i_max_a ripple_max_mv logic ored".split()),
    "critical_loops": set("name pins max_l_nh di_dt_a_ns".split()),
    "block": set("name type stage sheet parts ports critical_loops evidence reason source ic part l high low high_fets low_fets in out "
                 "low_side parallel unbalance current_a peak_a bus_current_a fsw_khz t_dead_ns stall_worst_case overshoot_v vgs_drive_v "
                 "inductive active_clamp gate_supply_v gate_supply_max_ma thermal_group_rth_c_per_w protects r duty r_tol ripple_max_mv startup_load_a damping_ohm damping_c_uf".split()),
}

# Questions no check here can answer. Each needs an evidence file or a reasoned "NA: ...".
OPEN_QUESTIONS: dict[str, tuple[str, ...]] = {
    "buck": ("stability",), "boost": ("stability",), "buck_boost": ("stability",), "linear": ("stability",),
    "switch": ("turn-off",), "half_bridge": ("turn-off",), "three_phase_bridge": ("turn-off",),
}
BOARD_QUESTIONS = {
    "fault": "open/short sweep of protection and power parts beyond the divider faults in C7",
    "startup": "rail sequence, inrush, hot-plug overshoot",
    "protection": "fuse, clamp, and FET energy (I2t, SOA) during a short",
}
# Logic-side blocks: a block of this type that names a supply net draws current from it like any load.
LOGIC_BLOCK_TYPES = ("mcu", "interface", "sensor", "analog")


def reasoned(text: Any) -> str:
    """Return the reason of a written-out exemption, or '' when it is missing or too short to mean anything."""
    t = re.sub(r"^NA:\s*", "", str(text or "").strip())
    return t if len(t) >= 10 else ""


def unknown_fields(where: str, data: Any, group: str) -> list[str]:
    """Name every field no check reads; 'note' and '_...' are free text."""
    out = []
    for key in sorted(set(data) - KNOWN_FIELDS[group]) if isinstance(data, dict) else []:
        if key == "note" or key.startswith("_"):
            continue
        near = difflib.get_close_matches(key, KNOWN_FIELDS[group], 1)
        out.append(f"{where}.{key} is read by no check" + (f"; did you mean {near[0]}?" if near else ""))
    return out


SI_WORDS = tuple((re.compile(rf"(?<![A-Za-z]){word}[- ]?{unit}s?\b", re.I), letter + unit[0].upper())
                 for word, letter in (("pico", "p"), ("nano", "n"), ("micro", "u"), ("milli", "m")) for unit in ("farad", "henry"))


def parse_si(value: str, unit: str) -> float | None:
    """Parse engineering values: '2,2uF 100V' -> 2.2e-6, '4n7' -> 4.7e-9, '10UF' and 'X7R 10uF' -> 1e-5, '1F 5.5V' -> 1.0."""
    v = value.strip().replace(",", ".")
    for word, letter in SI_WORDS:
        v = word.sub(letter, v)
    if unit == "F":  # '10pf'; 'mf' and 'MF' are read as milli by some, micro by others
        v = re.sub(r"(?<=\d)(\s*)([pnuPNU\u00b5\u03bc])f(?![A-Za-z])", r"\1\2F", v)
    elif unit == "H":
        v = re.sub(r"(?<=\d)(\s*)([nmuNU\u00b5\u03bc])h(?![A-Za-z])", r"\1\2H", v)
    scale = lambda p: UNIT_SCALE.get(p if p == "m" else p.lower()) if p != "M" else None
    if m := re.match(r"(\d+)([pnumPNU\u00b5\u03bc])(\d+)", v):
        return float(f"{m[1]}.{m[3]}") * scale(m[2])
    m = re.search(rf"(?<![\w.])(\d+(?:\.\d+)?)\s*([pnumPNUM\u00b5\u03bc]?){unit}(?![A-Za-z])", v) or re.match(r"(\d+(?:\.\d+)?)\s*([pnumPNU\u00b5\u03bc])(?![A-Za-z])", v)
    return float(m[1]) * k if m and (k := scale(m[2])) is not None else None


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


RATING_FIELD = re.compile(r"volt|rating|rated|remark|note|comment|spec|param", re.I)


@dataclass
class ComponentNode:
    ref: str
    value: str
    footprint: str
    sheet: str
    about: str
    sym: str = ""
    letter: str = ""  # what kind of part it is when its name does not say so (IC2, FET1)
    pins: dict[str, PinData] = field(default_factory=dict)
    # Spec-provided fields (never duplicated from netlist):
    kind: str = ""
    source: str = ""
    limits: dict[str, Any] = field(default_factory=dict)
    pin_specs: dict[str, dict[str, Any]] = field(default_factory=dict)
    i2c_addr: Any = None  # address, or how the address pins make it
    dnp: bool = False
    exclude_from_board: bool = False
    fields: dict[str, str] = field(default_factory=dict)

    def is_a(self, prefix: str) -> bool:
        return bool(re.match(prefix + r"\d", self.ref) or (self.letter and re.fullmatch(prefix, self.letter)))

    def rated_v(self) -> float | None:
        """Voltage rating: limits first, then the value ('10uF 50V'), then a symbol field such as 'Voltage' or 'min. 100V'."""
        if self.limits.get("v_abs_max") is not None:
            return float(self.limits["v_abs_max"])
        free = re.compile(r"remark|note|comment", re.I)  # "24V bus decoupling" is no rating, "min. 100V" is one
        meant = re.compile(r"(\bmin\b\.?|at least|rated|rating|>=?|≥)[^,;\d]{0,12}\d+(\.\d+)?\s*V|^\s*\d+(\.\d+)?\s*V(DC)?\s*$", re.I)
        told = [v if not free.search(k) else m[0] for k, v in self.fields.items() if RATING_FIELD.search(k) and (m := meant.search(v) or not free.search(k))]
        for text in (self.value, *told):
            if m := re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*V(?:DC)?(?![A-Za-z])", text.replace(",", "."), re.I):
                return float(m[1])
        if self.is_a("C") and (m := re.search(r"(?<![\w.])\d+(?:[.,]\d+)?\s*[pnuµμ]F?\s*[,;/ ]\s*(\d+(?:\.\d+)?)\s*V(?:DC)?(?![A-Za-z])", self.about, re.I)):
            return float(m[1])  # many write "22u,50V" into the description and only "22u" into the value
        for k, v in self.fields.items():
            if re.fullmatch(r"\s*(rated\s*)?volt(age|s)?(\s*(rating|rated|max))?\s*", k, re.I) and re.fullmatch(r"\s*\d+(\.\d+)?\s*", v):
                return float(v)
        return None

    def pin_net(self, fn_pattern: str) -> str | None:
        for p in self.pins.values():
            if re.fullmatch(fn_pattern, p.fn, re.I):
                return p.net
        return None

    def pins_on(self, net: str) -> list[str]:
        return [f"{self.ref}.{p.pin}" for p in self.pins.values() if p.net == net]

    def other_nets(self, net: str) -> list[str]:
        return [p.net for p in self.pins.values() if p.net != net]

    @property
    def ends(self) -> list[str]:
        """The two nets of a two-terminal part, however many pads it has (power resistors have three); [] for anything else."""
        nets = [p.net for p in self.pins.values()]
        return nets if len(nets) == 2 else list(dict.fromkeys(nets)) if len(set(nets)) == 2 else []


@dataclass
class NetNode:
    name: str
    short_name: str
    terminals: list[PinData] = field(default_factory=list)
    # Spec-provided & back-annotated fields:
    net_class: str = ""
    v_range: tuple[float, float] | None = None
    powered_when: str = "always"
    tied_to_ground: bool = False  # joined to ground by a net tie, or declared in 'grounds'
    rides: tuple[str, float, float] | None = None  # (net, lo, hi): always sits lo to hi volts above that net
    reset_given: bool = False  # its level during reset is declared, so C8 calculates it
    parasitics: dict[str, Any] = field(default_factory=dict)

    @property
    def is_gnd(self) -> bool:
        return self.tied_to_ground or bool(GROUND.match(self.short_name))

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
        self.unfitted: dict[str, ComponentNode] = {}
        self.arrays: dict[str, ComponentNode] = {}  # resistor packs as the board sees them; in nodes each resistor stands alone
        self.nets: dict[str, NetNode] = {}
        self.sheet_prefixes: list[str] = []
        self._short_index: dict[str, list[str]] = defaultdict(list)
        self.blocks: list[dict[str, Any]] = []
        self.supplies: dict[str, dict[str, Any]] = {}
        self.logic_families: dict[str, dict[str, Any]] = dict(BUILTIN_LOGIC_FAMILIES)
        self.ambient_c: tuple[float, float] | None = None
        self.copper_oz: tuple[float, float] = (0.0, 0.0)
        self.raw_r_mohm: dict[str, Any] = {}  # as written in the file, before rds_hot_mohm replaced it
        self.assumed: dict[str, str] = {}  # stable id -> what was assumed
        self._load_netlist(netlist_path)
        if spec is not None:
            self._apply_spec(spec)

    def sheet_short(self, name: str) -> str:
        if name.startswith("/"):
            for pref in self.sheet_prefixes:
                if name.startswith(pref):
                    return name[len(pref):]
        return short(name)

    def is_gnd_net(self, name: str) -> bool:
        if name in self.nets:
            return self.nets[name].is_gnd
        return bool(GROUND.match(self.sheet_short(name)))

    def _load_netlist(self, path: Path) -> None:
        if not path.is_file():
            raise Uncheckable(f"netlist file not found: {path}")
        try:
            root = read_xml(path)
        except ET.ParseError as exc:
            raise Uncheckable(f"malformed XML netlist {path}: {exc}") from exc
        self.sheet_prefixes = sorted(
            {s.get("name") or "" for s in root.iter("sheet") if (s.get("name") or "").startswith("/") and (s.get("name") or "") != "/"},
            key=len,
            reverse=True,
        )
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
            is_dnp = _xml_flag(comp, "dnp", ("dnp", "do not populate", "not fitted"))
            ex_board = _xml_flag(comp, "exclude_from_board", ("exclude_from_board",))
            cn = ComponentNode(
                ref=ref, value=val, footprint=fp, sheet=sheet, about=about,
                sym=(lib.get("part") or "") if lib is not None else "",
                dnp=is_dnp, exclude_from_board=ex_board,
                fields={(f.get("name") or ""): (f.text or "").strip() for f in comp.findall("./fields/field") if (f.text or "").strip()},
            )
            if is_dnp:
                self.unfitted[ref] = cn
            else:
                self.nodes[ref] = cn
        for n in root.iter("net"):
            name = (n.get("name") or "").strip()
            if not name:
                raise Uncheckable("netlist contains an unnamed <net>")
            if name in self.nets:
                raise Uncheckable(f"netlist contains duplicate net {name!r}")
            net_node = NetNode(name=name, short_name=self.sheet_short(name))
            for d in n.iter("node"):
                ref = (d.get("ref") or "").strip()
                pin = (d.get("pin") or "").strip()
                fn = (d.get("pinfunction") or "").strip()
                typ = (d.get("pintype") or "").strip()
                if not ref or not pin:
                    continue
                pd = PinData(ref=ref, pin=pin, net=name, fn=fn, kicad_type=typ)
                if ref in self.unfitted:
                    self.unfitted[ref].pins[pin] = pd
                    continue
                if ref not in self.nodes:
                    self.nodes[ref] = ComponentNode(ref=ref, value="", footprint="", sheet="/", about="")
                net_node.terminals.append(pd)
                self.nodes[ref].pins[pin] = pd
            self.nets[name] = net_node
            self._short_index[net_node.short_name].append(name)
        for ref, cn in list(self.nodes.items()):
            if own := array_parts({pad: p.fn for pad, p in cn.pins.items()}):
                self.arrays[ref] = self.nodes.pop(ref)
                for pad, name in own.items():
                    one = self.nodes.setdefault(f"{name}@{ref}", replace(cn, ref=f"{name}@{ref}", pins={}, limits={}, pin_specs={}, fields=dict(cn.fields)))
                    one.pins[pad] = replace(cn.pins[pad], ref=one.ref)
                    row = self.nets[cn.pins[pad].net].terminals
                    row[row.index(cn.pins[pad])] = one.pins[pad]
        for ref, cn in self.nodes.items():
            if "@" not in ref:
                cn.letter = part_kind(ref, cn.value, cn.footprint, cn.about, [p.fn for p in cn.pins.values()])
        # A net tie makes one conductor of two names (battery minus and GND): both are 0 V
        ties = [{p.net for p in c.pins.values()} for c in self.nodes.values() if c.is_a("NT") or re.search(r"net.?tie", f"{c.footprint} {c.sym}", re.I)]
        for _ in ties:
            for group in ties:
                if any(self.nets[n].is_gnd for n in group if n in self.nets):
                    for n in group:
                        self.nets[n].tied_to_ground = True
        if not self.nodes and not self.unfitted or not (any(c.pins for c in self.nodes.values()) or any(c.pins for c in self.unfitted.values())):
            raise Uncheckable(f"no components/pins in {path} (is this a KiCad XML netlist?)")

    def assume(self, key: str, text: str) -> None:
        self.assumed[key] = text

    def resolve_net(self, name: str) -> str:
        """Resolve a full or short net name; raises Uncheckable if missing or ambiguous."""
        if name in self.nets:
            return name
        hits = self._short_index.get(name) or []  # a path that does not match exactly may mean another sheet: no guess
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise Uncheckable(f"net {name!r} is ambiguous ({', '.join(hits[:4])}); use full net path")
        hints = [f"{nn.short_name!r} ({full})" for full, nn in sorted(self.nets.items()) if nn.short_name.rsplit("/", 1)[-1] == name]
        hint_msg = f" (did you mean {', '.join(hints[:3])}?)" if hints else ""
        raise Uncheckable(f"net {name!r} is not in the netlist{hint_msg}")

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
        for nname in spec.get("grounds") or []:  # returns behind a low-side shunt: 0 V for every voltage check
            self.nets[self.resolve_net(str(nname))].tied_to_ground = True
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
            try:
                nn = self.nets[self.resolve_net(nname)]
            except Uncheckable:
                continue  # C1 reports unknown/ambiguous nets explicitly
            if isinstance(ndata, (list, tuple, int, float)):
                nn.v_range = parse_range(ndata, f"nets[{nname!r}]")
            elif isinstance(ndata, dict):
                nn.net_class = str(ndata.get("class") or "")
                if ndata.get("v_range") is not None:
                    nn.v_range = parse_range(ndata["v_range"], f"nets[{nname!r}].v_range")
                if ndata.get("powered_when"):
                    nn.powered_when = str(ndata["powered_when"])
                if isinstance(ndata.get("parasitics"), dict):
                    nn.parasitics.update(ndata["parasitics"])
                nn.reset_given = ndata.get("reset") is not None
                if (ride := ndata.get("rides")) is not None:
                    if not isinstance(ride, dict) or not ride.get("on") or ride.get("v") is None:
                        raise Uncheckable(f"nets[{nname!r}].rides must be {{\"on\": net, \"v\": [lo, hi]}}")
                    nn.rides = (self.resolve_net(str(ride["on"])), *parse_range(ride["v"], f"nets[{nname!r}].rides.v"))
        for sname, sdata in self.supplies.items():  # a range given only under 'supplies' counts for every check
            try:
                nn = self.nets[self.resolve_net(sname)]
            except Uncheckable:
                continue
            if nn.v_range is None and sdata.get("v_range") is not None:
                nn.v_range = parse_range(sdata["v_range"], f"supplies.{sname}.v_range")
        self._resolve_rides()
        # Node metadata
        wrong: list[str] = []
        for ref, ndata in (spec.get("nodes") or {}).items():
            if ref in self.arrays and isinstance(ndata, dict):
                for one in (c for r, c in self.nodes.items() if r.endswith(f"@{ref}")):
                    one.source, one.limits = str(ndata.get("source") or "").strip(), dict(ndata.get("limits") or {})
                continue
            if ref not in self.nodes or not isinstance(ndata, dict):
                continue  # C1 reports missing/malformed node entries
            cn = self.nodes[ref]
            cn.kind = str(ndata.get("kind") or "")
            cn.source = str(ndata.get("source") or "").strip()
            cn.limits = dict(ndata.get("limits") or {})
            cn.pin_specs = {plain_name(k): v for k, v in (ndata.get("pin_specs") or {}).items()}
            cn.i2c_addr = ndata.get("i2c_addr")
            for key, val in cn.limits.items():  # a negative time or charge, or 90 for 90 %, would erase a loss without a trace
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val < 0:
                    wrong.append(f"nodes.{ref}.limits.{key} cannot be negative (got {val!r})")
            for key, rule, good in (("fsw_khz", "above 0", lambda x: x > 0), ("tol", "a fraction below 1", lambda x: x < 1)):
                val = cn.limits.get(key)
                if any(isinstance(x, (int, float)) and not isinstance(x, bool) and not good(x) for x in (val if isinstance(val, list) else [val])):
                    wrong.append(f"nodes.{ref}.limits.{key} must be {rule} (got {val!r})")
            if cn.limits.get("efficiency") is not None and not 0.0 < float(cn.limits["efficiency"]) < 1.0:
                wrong.append(f"nodes.{ref}.limits.efficiency must be a fraction between 0 and 1 (got {cn.limits['efficiency']!r})")
        for b in self.blocks:
            for key in ("current_a", "peak_a", "bus_current_a", "fsw_khz", "t_dead_ns", "overshoot_v", "damping_ohm", "damping_c_uf") if isinstance(b, dict) else ():
                if b.get(key) is not None and float(b[key]) < 0:
                    wrong.append(f"block {b.get('name')!r}: {key} cannot be negative (got {b[key]!r})")
        for ref in {r for b in self.blocks if isinstance(b, dict) and b.get("type") == "series" for r in self.twins(b) if r in self.nodes}:
            lim = self.nodes[ref].limits  # a FET in a series block may name its resistance either way
            if any(isinstance(lim.get(k), (str, list, dict, bool)) for k in ("r_mohm", "rds_hot_mohm")):
                wrong.append(f"nodes.{ref}.limits: r_mohm and rds_hot_mohm must be numbers")
            elif lim.get("rds_hot_mohm"):
                self.raw_r_mohm[ref] = lim.get("r_mohm")
                if float(lim["rds_hot_mohm"]) > 2.5 * float(lim.get("r_mohm") or 0.0):  # more than heat explains, also for high-voltage types: one of them is from another part
                    lim["r_mohm"] = float(lim["rds_hot_mohm"])
        if wrong:  # all of them at once, so one pass over the file fixes them
            raise Uncheckable("; ".join(wrong))

    def coil_of(self, block: dict[str, Any]) -> tuple[str, str, str] | None:
        """Find the converter inductor attached to the IC's switch pin: (inductor_ref, sw_net, other_net)."""
        if block.get("type") == "buck_boost":
            leg = buck_boost_legs(self, block)
            return (leg["coil"], leg["sw_in"], leg["sw_out"]) if leg else None
        ic = block.get("ic")
        if not ic or ic not in self.nodes:
            return None
        sw = self.nodes[ic].pin_net(r"(SW|LX|PH|PHASE|VSW)\d?")
        if not sw or sw not in self.nets:
            return None
        for t in self.nets[sw].terminals:
            if t.ref != ic and self.nodes[t.ref].is_a("L"):
                others = sorted(self.nodes[t.ref].other_nets(sw), key=self.is_gnd_net)  # a grounded shield or mounting pad is not the other end
                if others:
                    return t.ref, sw, others[0]
        return None

    def _resolve_rides(self) -> None:
        """A net that rides on another one (gate, cell tap, sense line) takes its range from there unless one is given."""
        for nn in self.nets.values():
            chain = self.ride_chain(nn.name)
            base = self.nets[chain[-1][0]]
            if len(chain) > 1 and nn.v_range is None and (rng := (0.0, 0.0) if base.is_gnd else base.v_range):
                nn.v_range = (rng[0] + chain[-1][1], rng[1] + chain[-1][2])

    def ride_chain(self, net: str) -> list[tuple[str, float, float]]:
        """[(net below, lo, hi)]: how far `net` sits above itself (0 V), above the net it rides on, and so on down."""
        chain, lo, hi = [(net, 0.0, 0.0)], 0.0, 0.0
        while (nn := self.nets.get(net)) is not None and (ride := nn.rides) is not None:
            net, lo, hi = ride[0], lo + ride[1], hi + ride[2]
            if any(net == n for n, _, _ in chain):
                raise Uncheckable(f"nets.{self.sheet_short(net)}.rides leads back to itself")
            chain.append((net, lo, hi))
        return chain

    def ride_dv(self, net_a: str, net_b: str) -> float | None:
        """Largest |V(a) - V(b)| when one rides on the other or both ride on a common net; None when 'rides' does not tie them.

        Two nets that only meet at ground are two sources, and one may be off. Two that ride side by side (two gates on one rail)
        may each be off too, so 0 V above the common net belongs to both ranges.
        """
        up, down = self.ride_chain(net_a), {n: (lo, hi) for n, lo, hi in reversed(self.ride_chain(net_b))}
        for n, lo, hi in up:
            meets = n if n in down else next((x for x in down if self.is_gnd_net(x)), None) if self.is_gnd_net(n) else None
            if meets is None:
                continue
            blo, bhi = down[meets]
            if n == net_a or meets == net_b:  # one below the other
                return max(abs(lo - bhi), abs(hi - blo))
            if self.is_gnd_net(n) or self.nets[net_a].powered_when != self.nets[net_b].powered_when:
                return None
            return max(abs(min(lo, 0.0) - max(bhi, 0.0)), abs(max(hi, 0.0) - min(blo, 0.0)))
        return None

    def body_diodes(self, b: dict[str, Any]) -> list[bool | None]:
        """For each transistor of a switch: does its body diode conduct from input to output? None when pins or channel do not tell."""
        if b.get("type") != "switch" or not b.get("in") or not b.get("out"):
            return []
        try:
            ends, seen = (self.resolve_net(str(b["in"])), self.resolve_net(str(b["out"]))), []
        except Uncheckable:
            return []
        for ref in self.twins(b):
            cn = self.nodes.get(ref)
            d, src = (cn.pin_net(r"D\d?|DRAIN"), cn.pin_net(r"S\d?|SOURCE")) if cn else (None, None)
            text = f"{cn.about} {cn.value} {cn.sym}" if cn else ""
            word = lambda c: bool(re.search(rf"{c}MOS|(?<![A-Za-z]){c}-?CH(?!IP)|{c}FET", text, re.I))  # not the "n-ch" of "on-chip"
            kind = cn.kind if cn else ""
            p_type = kind == "mosfet_p" if kind in ("mosfet_p", "mosfet_n") else word("P") if word("P") != word("N") else None
            seen.append(None if d is None or src is None or set(ends) != {d, src} or p_type is None else (d, src) == (ends if p_type else ends[::-1]))
        return seen

    def body_diode_forward(self, b: dict[str, Any]) -> bool | None:
        """True when any transistor of a switch conducts from input to output while off, False when all block, None when unknown."""
        seen = self.body_diodes(b)
        return True if True in seen else None if None in seen or not seen else False

    def back_to_back(self, b: dict[str, Any]) -> dict[str, Any] | None:
        """The switch in series with b whose body diodes all point the other way, if no block feeds or loads the net between them."""
        mine = self.body_diode_forward(b)
        if mine is None or len(set(self.body_diodes(b))) != 1:  # transistors side by side that point both ways block nothing
            return None
        nets = lambda x: [self.resolve_net(str(x[k])) for k in ("in", "out") if x.get(k)] + [self.resolve_net(str(p["net"])) for p in x.get("ports") or [] if isinstance(p, dict) and p.get("net")]
        ends = {self.resolve_net(str(b[k])) for k in ("in", "out")}
        for o in self.blocks:
            if o is b or self.body_diode_forward(o) in (None, mine) or len(set(self.body_diodes(o))) != 1:
                continue
            far = {self.resolve_net(str(o[k])) for k in ("in", "out")}
            mid = ends & far
            if len(mid) != 1 or len(ends | far) != 3:  # side by side is not in series
                continue
            in_line = self.resolve_net(str(b["out"])) == self.resolve_net(str(o["in"])) or self.resolve_net(str(b["in"])) == self.resolve_net(str(o["out"]))
            if in_line and not any(x is not b and x is not o and x.get("type") != "clamp" and mid & set(nets(x)) for x in self.blocks):
                return o
        return None

    def freewheel(self, b: dict[str, Any]) -> str | None:
        """The diode from ground to the switch node of a buck, whichever way it is drawn."""
        hit = self.coil_of(b) if b.get("type") == "buck" else None
        return next((t.ref for t in self.nets[hit[1]].terminals if self.nodes[t.ref].is_a("D") and any(self.is_gnd_net(n) for n in self.nodes[t.ref].other_nets(hit[1]))
                     and not re.search(r"\bTVS\b|SM[ABCDF]J|SMF\d|P[46]SM|1\.5KE|zener|BZ[TXV]|MMSZ|MMBZ|1N47|PESD|USBLC|SRV05|ESD[- ]?(diode|array|suppress|protection (diode|array))", f"{self.nodes[t.ref].value} {self.nodes[t.ref].about}", re.I)), None) if hit else None

    def pin_feeds(self) -> set[str]:
        """Nets on which a chip pin, no supply, feeds an LED."""
        def find(names: list[str]) -> set[str]:
            out = set()
            for n in names:
                try:
                    out.add(self.resolve_net(n))
                except Uncheckable:
                    pass  # a wrong name is reported where it is used
            return out

        def drives(t: Any) -> bool:
            cn = self.nodes[t.ref]
            kind = t.kicad_type.split("+")[0]
            return cn.is_a("U") and (kind in ("output", "bidirectional", "tri_state", "open_collector", "open_emitter") or kind in ("passive", "unspecified", "") and not re.search(r"\bTVS\b|USBLC|\bESD[- ]?(diode|array|suppress|protection)", f"{cn.value} {cn.about}", re.I)
                                       and not re.search(r"(?:^|_)(?:[ADP]?V(?:DD|CC)(?:A|IO|Q)?|P?VIN|VBUS|VBAT)(?:$|\d|_)", t.fn, re.I))

        nets = find([str(b["in"]) for b in self.blocks if b.get("type") == "led" and b.get("in")]) - find([str(n) for n in [*self.supplies, *(b["out"] for b in self.blocks if b.get("out"))]])
        others = find([str(b["in"]) for b in self.blocks if b.get("type") != "led" and b.get("in")])
        return {n for n in nets - others if not self.nets[n].is_supply and not any(t.kicad_type.startswith("power") for t in self.nets[n].terminals) and any(drives(t) for t in self.nets[n].terminals)}

    def twins(self, b: dict[str, Any]) -> list[str]:
        """The part of a series or switch block and every part wired in parallel with it."""
        return [str(r) for r in dict.fromkeys([b.get("part"), *(b.get("parallel") or [])]) if r]

    def share(self, b: dict[str, Any]) -> float:
        """Share of the current in the hardest-working of the parallel parts."""
        n = len(self.twins(b))
        if n < 2:
            return 1.0
        k = float(b.get("unbalance") or 1.2)
        if b.get("unbalance") is None:
            self.assume("parallel-unbalance", "the hardest-working of parallel parts carries 1.2 times its even share (unbalance)")
        return min(1.0, k / n)

    def split_heat(self, b: dict[str, Any], watts: float) -> dict[str, float]:
        """Heat per part of a parallel group; the first one named stands for the hardest-working, P = I^2 R."""
        refs = self.twins(b)
        even = watts / max(1, len(refs))
        return {r: even * (self.share(b) * len(refs)) ** 2 if k == 0 else even for k, r in enumerate(refs)}

    def block_members(self, b: dict[str, Any]) -> set[str]:
        """All component refs owned by block b (explicit refs, patterns, sheet filter, auto-attached inductor)."""
        found: set[str] = set()
        for pat in b.get("parts") or []:
            found |= {r for r in self.nodes if fnmatch.fnmatchcase(r.split("@")[-1], str(pat)) or r == str(pat)}
        if b.get("sheet"):
            sh = str(b["sheet"])
            found |= {r for r, cn in self.nodes.items() if cn.sheet == sh}
        for key in ("ic", "part", "l", "high", "low"):
            if b.get(key):
                found.add(str(b[key]))
        found |= {str(r) for r in b.get("parallel") or []}
        for key in ("high_fets", "low_fets"):
            for r in b.get(key) or []:
                found.add(str(r))
        if b.get("type") in COIL_TYPES and (hit := self.coil_of(b)):
            found.add(hit[0])
        if b.get("type") == "buck_boost":
            found |= set(transistors(buck_boost_legs(self, b)))
        return found


# ---------------------------------------------------------------------------
# C1: Schema, Netlist Agreement, Datasheet Provenance & Fail-Closed Coverage
# ---------------------------------------------------------------------------

def _supply_pins(g: BoardGraph, b: dict[str, Any], cn: ComponentNode, add) -> None:
    """Supply pins of a regulator or switch that sit on another net than the one the block names: what does that net do to the chip?"""
    try:
        rail = g.nets[g.resolve_net(str(b["in"]))]
    except Uncheckable:
        return
    fed = {p.net for p in cn.pins.values() if p.kicad_type.startswith("power_in") and not g.is_gnd_net(p.net)}
    fed = fed or {p.net for p in cn.pins.values() if re.fullmatch(r"(P?V)?IN\d?|VI|VDD|VCC", p.fn, re.I) and not g.is_gnd_net(p.net)}
    top = next(((float(cn.limits[k]), k) for k in ("vin_max", "v_abs_max") if cn.limits.get(k)), None)
    for n in sorted(fed - {rail.name}):
        if not (span := g.nets[n].v_range):
            continue
        if top and span[1] > top[0]:  # a second supply pin may have a rating of its own
            add("REVIEW" if rail.name in fed else "VIOLATION", b["name"], "input-overvoltage", f"{cn.ref} takes its supply from {g.sheet_short(n)}, which reaches {span[1]:g} V, above its {top[1]} of {top[0]:g} V"
                + (f"; its other supply pin is on {g.sheet_short(rail.name)}, so compare the rating of this one" if rail.name in fed else ""))
        elif span[0] < -0.3 and rail.name not in fed and (rail.v_range is None or rail.v_range[0] >= -0.3):  # with its own rail in place, this is the negative side of a split supply
            add("VIOLATION", b["name"], "input-overvoltage", f"{cn.ref} takes its supply from {g.sheet_short(n)}, which goes down to {span[0]:g} V")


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

    odd: list[str] = []
    for ref, nd in (g.spec.get("nodes") or {}).items():
        if isinstance(nd, dict):
            odd += unknown_fields(f"nodes.{ref}", nd, "node") + unknown_fields(f"nodes.{ref}.limits", nd.get("limits"), "limits")
            for pin, ps in (nd.get("pin_specs") or {}).items():
                odd += unknown_fields(f"nodes.{ref}.pin_specs.{pin}", ps, "pin_specs")
    for nname, nd in (g.spec.get("nets") or {}).items():
        odd += unknown_fields(f"nets.{nname}", nd, "net")
    for fam, fd in (g.spec.get("logic_families") or {}).items():
        odd += unknown_fields(f"logic_families.{fam}", fd, "logic_families")
        odd += [f"logic_families.{fam}.{k} is missing, so its margin cannot be calculated" for k in ("vil_max", "vih_min", "vol_max", "voh_min") if isinstance(fd, dict) and fd.get(k) is None]
    for sname, sd in g.supplies.items():
        odd += unknown_fields(f"supplies.{sname}", sd, "supply")
    for b in selected_blocks:
        odd += unknown_fields(f"block '{b['name']}'", b, "block")
        for group, key in (("port", "ports"), ("critical_loops", "critical_loops")):
            for item in b.get(key) or []:
                odd += unknown_fields(f"block '{b['name']}'.{key}", item, group)
    for text in odd:
        add("UNCHECKABLE", "board", "unknown-field", text)

    # 2. Validate raw spec 'nodes' and 'nets' keys against the real netlist
    for ref, ndata in (g.spec.get("nodes") or {}).items():
        if ref in g.unfitted:
            add("VIOLATION", "board", "dnp-part", f"nodes.{ref} is marked DNP (unfitted) in netlist.xml")
            continue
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
            if lv is None or isinstance(lv, bool) or lk == "i_max_from_r":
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
                if cn.is_a("L") and limits.get("isat_a") and limits.get("irms_a"):  # one printed current is the lower of the two
                    keys = (min(("isat_a", "irms_a"), key=lambda k: parse_range(limits[k])[1]),) if all(isinstance(limits[k], (int, float)) for k in ("isat_a", "irms_a")) else ()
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
        for pkey in map(plain_name, ndata.get("pin_specs") or {}):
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
            if conn in g.unfitted:
                add("VIOLATION", "board", "dnp-part", f"supplies.{sname!r} names connector {conn!r} which is marked DNP (unfitted)")
            elif conn not in g.nodes:
                add("VIOLATION", "board", "ghost-supply-conn", f"supplies.{sname!r} names connector {conn!r} which is not in netlist")
            elif not g.nodes[conn].pins_on(snet):
                add("VIOLATION", "board", "supply-wiring", f"supplies.{sname!r}: connector {conn} has no pin on {g.sheet_short(snet)}")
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
        "buck_boost": ("ic", "in", "out"),
        "linear": ("ic", "in", "out"),
        "series": ("part", "in", "out"),
        "switch": ("part", "in"),
        "clamp": ("part", "in"),
        "half_bridge": ("high", "low", "in", "current_a", "fsw_khz"),
        "three_phase_bridge": ("high_fets", "low_fets", "in", "current_a", "fsw_khz"),
        "filter": ("l", "in", "out"),
        "load": ("in",),
        "led": ("parts", "r", "in"),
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
        part_refs = [str(b[k]) for k in ("ic", "part", "l", "high", "low") if b.get(k)] + [str(r) for r in b.get("parallel") or []]
        if btype in ("series", "switch") and (lead := g.nodes.get(str(b.get("part")))) is not None:
            legs = lambda cn: {p.net for p in cn.pins.values() if not re.fullmatch(r"G\d?|GATE", p.fn, re.I)}
            for r in g.twins(b)[1:]:
                if r in g.nodes and legs(g.nodes[r]) != legs(lead):
                    add("VIOLATION", name, "parallel-mismatch", f"{r} is listed in parallel with {lead.ref} but is wired to {', '.join(sorted(g.sheet_short(n) for n in legs(g.nodes[r])))}")
            if len(legs(lead)) == 2 and lead.is_a("Q"):
                rest = sorted(r for r, cn in g.nodes.items() if r not in g.twins(b) and cn.is_a("Q") and legs(cn) == legs(lead))
                if rest:
                    add("MISSING", name, "parallel-part", f"{', '.join(rest)} sit(s) between the same two nets as {lead.ref}; list them under 'parallel' or the current is judged on one part")
        for k in ("high_fets", "low_fets"):
            part_refs += [str(r) for r in (b.get(k) or [])]
        for r in part_refs:
            if r in g.unfitted:
                add("VIOLATION", name, "dnp-part", f"block references {r!r} which is marked DNP (unfitted) in the netlist")
            elif r not in g.nodes:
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
                if not any(g.is_gnd_net(n) for n in pin_nets):  # a net name is no proof of a return path; a < 1 ohm resistor to GND is
                    has_shunt = any(
                        g.nodes[t.ref].is_a("R") and (rv := ohms(g.nodes[t.ref].value)) is not None and rv < 1.0
                        and any(g.is_gnd_net(x) for x in g.nodes[t.ref].other_nets(pn))
                        for pn in pin_nets for t in g.nets[pn].terminals
                    )
                    if not has_shunt:
                        add("REVIEW", name, "low-side-return", f"low-side switch {prim} has no GND or <1 ohm shunt return on its pins")
            elif btype == "buck_boost" and transistors(buck_boost_legs(g, b)):
                ends = []  # the transistors sit on the rails, not the controller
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
                    others = sorted({g.sheet_short(n) for n in pin_nets if not g.is_gnd_net(n)})[:6]
                    add("VIOLATION", name, "wiring-mismatch",
                        f"{prim} has no pin on {g.sheet_short(rnet)} (claimed as '{side}'); pins are on {', '.join(others)}")
                # Named supply pin cannot be hidden by an enable pin on the same net
                pat = r"P?V?IN\d?|PVIN" if side == "in" else r"V?OUT\d?"
                named = {p.net for p in cn.pins.values() if re.fullmatch(pat, p.fn, re.I)}
                logic_in = not any(p.kicad_type.startswith("power") for p in cn.pins.values() if re.fullmatch(pat, p.fn, re.I))
                if side == "in" and logic_in and not g.is_gnd_net(rnet) and any(p.net == rnet and p.kicad_type.startswith("power_in") for p in cn.pins.values()):
                    named = set()  # high-side switch: VCC carries the power, IN is its logic input
                if named and rnet not in named and rnet in pin_nets:
                    add("VIOLATION", name, "wiring-pin-role",
                        f"{prim} {side}put pin is on {', '.join(sorted(g.sheet_short(x) for x in named))}, not {g.sheet_short(rnet)}")
            if b.get("in") and cn.is_a("U"):
                _supply_pins(g, b, cn, add)
            # A MOSFET switch whose body diode points from input to output can never turn off
            if btype == "switch" and b.get("out") and prim in g.nodes and g.nodes[prim].is_a("Q") and g.body_diode_forward(b) is None and {"D", "S"} <= {re.sub(r"\d+$", "", p.fn).upper()[:1] for p in g.nodes[prim].pins.values()}:
                add("REVIEW", name, "channel-unknown", f"{prim} ({g.nodes[prim].value}): nothing tells an N- from a P-channel part, so the direction of its body diode is not checked; give nodes.{prim}.kind as mosfet_n or mosfet_p")
            if btype == "switch" and g.body_diode_forward(b):
                if mate := g.back_to_back(b):
                    add("INFO", name, "back-to-back-switch", f"{prim} and {mate['part']} block in opposite directions: the path is open only while both are off")
                    mid = {g.resolve_net(str(b[k])) for k in ("in", "out")} & {g.resolve_net(str(mate[k])) for k in ("in", "out")}
                    if plugs := sorted({t.ref for n in mid for t in g.nets[n].terminals if g.nodes[t.ref].is_a("(J|P|CN|CON|X|TB)")}):
                        add("REVIEW", name, "open-middle", f"{', '.join(plugs)} sit(s) on {', '.join(g.sheet_short(n) for n in mid)} between {prim} and {mate['part']}: whatever is connected there stays joined to one side through a body diode")
                else:
                    add("VIOLATION", name, "body-diode-bypass", f"{prim}: its body diode conducts from {b['in']} to {b['out']}, so the switch never opens (swap drain and source)")
            # Active-high EN/SHDN tied directly to GND keeps the rail permanently off
            if btype in ("buck", "boost", "buck_boost", "linear", "series"):
                for p in cn.pins.values():
                    if re.fullmatch(r"(EN|ENABLE|ON|SHDN|RUN|CE)\d?(/.*)?", p.fn, re.I) and g.is_gnd_net(p.net):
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

        if btype == "boost" and b.get("ic") in g.nodes and b.get("in"):
            hit = g.coil_of(b)
            if not hit:
                add("VIOLATION", name, "missing-inductor", f"no inductor found on switch pin of {b['ic']}")
            else:
                try:
                    if hit[2] != (in_net := g.resolve_net(str(b["in"]))):
                        add("VIOLATION", name, "inductor-input", f"{hit[0]} comes from {short(hit[2])}, not from {short(in_net)}")
                except Uncheckable:
                    pass

        if btype == "buck_boost" and b.get("ic") in g.nodes and b.get("in") and b.get("out"):
            try:
                for lv, rule, text in wiring_faults(g, b, buck_boost_legs(g, b)):
                    add(lv, name, rule, text)
            except Uncheckable:
                pass  # a wrong net name is reported above

        # Required datasheet limits & provenance check per block
        check_pairs: list[tuple[str, str]] = []
        if btype in ("buck", "boost", "linear") and b.get("ic"):
            check_pairs.append((b["ic"], btype))
            if btype in ("buck", "boost") and (hit := g.coil_of(b)):
                check_pairs.append((hit[0], "inductor"))
        elif btype == "buck_boost" and b.get("ic"):
            leg = buck_boost_legs(g, b)
            check_pairs += [(b["ic"], chip_role(leg))] + ([(leg["coil"], "inductor")] if leg else []) + [(r, "half_bridge") for r in transistors(leg)]
        elif btype in ("series", "switch", "clamp") and b.get("part"):
            check_pairs += [(r, btype) for r in (g.twins(b) if btype != "clamp" else [b["part"]])]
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
            if "rds_ls_mohm" in lack and role == "buck" and (free := g.freewheel(b)):  # a diode takes the place of the lower transistor
                fl = g.nodes[free].limits
                lack = [k for k in lack if k != "rds_ls_mohm"] + [f"{free}.{k}" for k in ("vf_v", "i_max_a", "v_abs_max") if fl.get(k) is None and not (k == "vf_v" and cn.limits.get("diode_vf_v"))] + ([] if g.nodes[free].source else [f"{free}.source"])
            if not cn.source:
                lack.append("source")
            if lack:
                add("MISSING", name, "missing-limits", f"{ref} ({cn.value}): missing {', '.join(lack)}")

    # 4. Whole-board coverage (skipped only when auditing a single standalone block)
    if target_block is None:
        owners: dict[str, list[str]] = defaultdict(list)
        helpers: set[str] = set()  # small parts whose block follows from the wiring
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
            if b.get("type") in COIL_TYPES and (hit := g.coil_of(b)):
                rails |= {hit[1], hit[2]}
        makers |= g.pin_feeds()

        for r, name in _helper_diodes(g).items():
            if r not in owners:
                owners[r].append(name)
                helpers.add(r)
        active = [r for r in sorted(g.nodes) if is_active(g, r)]
        active += [
            r for r in sorted(g.nodes)
            if RAIL_TOUCH_REF_RE.match(r) and r not in active
            and any(p.net in rails and not g.is_gnd_net(p.net) for p in g.nodes[r].pins.values())
        ]
        orphans = [r for r in active if r not in owners]
        if orphans:
            sample = ", ".join(f"{r} ({g.nodes[r].value})" for r in orphans[:10])
            more = f" ... (+{len(orphans) - 10} more)" if len(orphans) > 10 else ""
            add("MISSING", "board", "unowned-parts", f"{len(orphans)} active/power part(s) belong to no block: {sample}{more}")
        dup_owners = [f"{r} ({' + '.join(dict.fromkeys(owners[r]))})" for r in active if len(set(owners[r])) > 1 and not g.nodes[r].is_a("U")]
        if dup_owners:
            add("REVIEW", "board", "duplicate-owner", f"non-IC part(s) owned by multiple blocks: {', '.join(dup_owners[:8])}")

        # Owning a part is not calculating it: name every power part no formula touches
        by_name = {b["name"]: b for b in g.blocks}
        used = {str(r) for b in g.blocks for k in ("ic", "part", "l", "high", "low") for r in [b.get(k)] if r and b.get("type") != "other"}
        used |= {r for b in g.blocks if b.get("type") == "led" for r in g.block_members(b)}
        used |= {str(r) for b in g.blocks for k in ("high_fets", "low_fets") for r in b.get(k) or []}
        used |= {r for b in g.blocks if b.get("type") in ("series", "switch") for r in g.twins(b)}
        used |= {hit[0] for b in g.blocks if b.get("type") in COIL_TYPES and (hit := g.coil_of(b))}
        used |= {r for b in g.blocks if b.get("type") == "buck_boost" for r in transistors(buck_boost_legs(g, b))}
        counts = ("load", *LOGIC_BLOCK_TYPES)  # a chip in one of these is covered by the current of the block
        idle_by_block: dict[str, list[str]] = defaultdict(list)
        for r in active:
            if r in used or r in helpers or not owners.get(r) or ((re.match(r"RT\d", r) or g.nodes[r].is_a("(U|Y)")) and any(by_name[n].get("type") in counts for n in owners[r])):
                continue
            idle_by_block[owners[r][0]].append(r)
        for name, refs in idle_by_block.items():
            why = reasoned(by_name[name].get("reason"))
            on_rail = [r for r in refs if any(p.net in rails and not g.is_gnd_net(p.net) for p in g.nodes[r].pins.values())]
            signal = [r for r in refs if r not in on_rail]
            if on_rail:
                add("REVIEW" if why else "MISSING", name, "uncalculated-parts",
                    f"{len(on_rail)} part(s) on a power rail get no calculation: {', '.join(on_rail[:8])}" + (f" (reason: {why})" if why else "; give them a power block, or write 'reason' for leaving them out"))
            if signal and not why:
                add("REVIEW", name, "uncalculated-signal-parts", f"{len(signal)} small part(s) away from the rails are not calculated: {', '.join(signal[:8])}")

        # Unfed input rails (no block outputs them and not in supplies)
        unfed = set()
        for b in g.blocks:
            if b.get("in"):
                try:
                    rn = g.resolve_net(str(b["in"]))
                    if rn not in makers and not g.is_gnd_net(rn):
                        unfed.add(g.sheet_short(rn))
                except Uncheckable:
                    pass
        if unfed:
            add("MISSING", "board", "orphan-rail", f"no block or supply feeds: {', '.join(sorted(unfed))}")

        # Multi-rail ICs must be counted on every power rail they draw from
        counted = set()
        idle = {r for r in owners if all(by_name[n].get("type") == "other" for n in owners[r])}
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
                if p.kicad_type.startswith("power_in") and p.net in rails and not g.is_gnd_net(p.net):
                    if (r, p.net) not in counted and r not in lost_by_rail[p.net]:
                        lost_by_rail[p.net].append(r)
        for rn, refs in sorted(lost_by_rail.items()):
            add("MISSING", "board", "uncounted-rail-load",
                f"power_in of {', '.join(refs[:8])} on {g.sheet_short(rn)} is not owned by any block on that rail")

        cov = f"{len(active) - len(orphans)}/{len(active)} active/power parts owned across {len(g.blocks)} blocks"
    else:
        cov = f"standalone block '{target_block}' (whole-board coverage NOT checked)"

    return _summarize("c1_integrity", "C1 Integrity, Agreement & Coverage", findings, cov)


def _merge_alike(findings: list[Finding]) -> list[Finding]:
    """Parts that share one finding word for word become one line: 'Q2, Q3, Q4 V_DS: ...'."""
    lead = re.compile(r"([A-Z]{1,3}\d+)(?=[ :])")
    groups: dict[tuple, list[Finding]] = {}
    for f in findings:
        m = lead.match(f.text)
        groups.setdefault((f.level, f.rule, f.scope, f.text[m.end():] if m else f.text, bool(m)), []).append(f)
    out = []
    for (*_, tail, named), same in groups.items():
        refs = list(dict.fromkeys(lead.match(f.text)[1] for f in same)) if named else []
        out += [replace(same[0], text=", ".join(refs) + tail)] if len(refs) > 1 else same
    return out


def _summarize(check: str, title: str, findings: list[Finding], coverage: str) -> CheckSummary:
    findings = _merge_alike(findings)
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


def _helper_diodes(g: BoardGraph) -> dict[str, str]:
    """Diodes that belong to a block by their wiring: gate to source of its transistor, or switch node to ground of its buck."""
    out: dict[str, str] = {}
    for b in g.blocks:
        fets = g.twins(b) if b.get("type") == "switch" else [str(r) for k in ("high", "low") for r in [b.get(k)] if r] + [str(r) for k in ("high_fets", "low_fets") for r in b.get(k) or []]
        bridge = transistors(buck_boost_legs(g, b)) if b.get("type") == "buck_boost" else []
        pairs = [{g.nodes[r].pin_net(r"G\d?|GATE"), g.nodes[r].pin_net(r"S\d?|SOURCE")} for r in [*fets, *bridge] if r in g.nodes]
        pairs += [{g.nodes[r].pin_net(r"D\d?|DRAIN"), g.nodes[r].pin_net(r"S\d?|SOURCE")} for r in bridge]  # a diode beside the body diode
        for ref, cn in g.nodes.items():
            if cn.is_a("D") and len(cn.ends) == 2 and any(set(cn.ends) == p or _behind_gate_resistor(g, cn.ends, p) for p in pairs):
                out.setdefault(ref, b["name"])
            elif cn.is_a("D") and b.get("type") == "buck" and (hit := g.coil_of(b)) and hit[1] in cn.ends and any(g.is_gnd_net(n) for n in cn.ends):
                out.setdefault(ref, b["name"])
    return out


def _behind_gate_resistor(g: BoardGraph, ends: list[str], pair: set[str | None]) -> bool:
    """One end on the source, the other one series resistor away from the gate."""
    for src, far in (ends, ends[::-1]):
        if src in pair and any(n != src and n in pair for t in g.nets[far].terminals if g.nodes[t.ref].is_a("R") for n in g.nodes[t.ref].other_nets(far)):
            return True
    return False


def note_if_nothing_checked(g: BoardGraph, add, check_id: str, what: str) -> None:
    """A check that found nothing to look at is not a pass, unless the spec says in words why it does not apply."""
    why = reasoned((g.spec.get("not_applicable") or {}).get(check_id))
    if why:
        add("INFO", "board", "not-applicable", why)
    else:
        add("MISSING", "board", "nothing-checked", f"{what}; if that is right, say why under not_applicable.{check_id}")


def check_open_questions(g: BoardGraph, target_block: str | None = None) -> CheckSummary:
    """List what C1-C8 cannot calculate and what was given instead. A file only shows that someone looked: REVIEW."""
    findings: list[Finding] = []
    add = lambda lv, sc, rule, txt: findings.append(Finding("open_questions", lv, sc, rule, txt))

    def ask(scope: str, topic: str, given: Any, what: str) -> None:
        reader = ""
        if isinstance(given, dict):
            reader, given = str(given.get("reviewed_by") or "").strip(), given.get("file")
        text = str(given or "").strip()
        if text.startswith("NA:") and reasoned(text):
            add("INFO", scope, topic, f"not applicable: {reasoned(text)}")
        elif text and any((d / text).is_file() and (d / text).stat().st_size > 0 for d in (g.root, g.root.parent)):  # beside the graph file, or from the project root
            add("INFO" if reader else "REVIEW", scope, topic, f"{text} read by {reader}" if reader else f"not calculated here, a person must read {text} (then: {{\"file\": ..., \"reviewed_by\": ...}})")
        elif text.startswith("NA:"):
            add("MISSING", scope, topic, f"{text!r} is too short to be a reason; say why this question does not apply")
        else:
            add("MISSING", scope, topic, f"evidence file not found: {text}" if text else f"{what}: no calculation and no evidence")

    for b in g.blocks:
        if target_block is None or b.get("name") == target_block:
            for topic in OPEN_QUESTIONS.get(b.get("type"), ()):
                ask(b["name"], topic, (b.get("evidence") or {}).get(topic), f"{topic} of this {b['type']} block")
    if target_block is None:
        for topic, what in BOARD_QUESTIONS.items():
            ask("board", topic, (g.spec.get("evidence") or {}).get(topic), what)
    return _summarize("open_questions", "Open Questions (not calculated by C1-C8)", findings, f"{len(findings)} question(s)")


# ---------------------------------------------------------------------------
# Draft & Migration commands
# ---------------------------------------------------------------------------

def _blank_limits(role: str) -> dict[str, Any]:
    return {k: None for k in BLOCK_LIMIT_NEEDS[role]}


def _draft_stackup_oz(board_path: str | None) -> list[float]:
    """Read [outer_oz, inner_oz] from a .kicad_pcb stackup when supplied."""
    if not board_path:
        return [1.0, 0.5]
    from pcb_audit import load_board
    b = load_board(Path(board_path))
    outer = [v for k, v in b.stackup.items() if k in ("F.Cu", "B.Cu")]
    inner = [v for k, v in b.stackup.items() if k.startswith("In")]
    def _oz(vals: list[float], default: float) -> float:
        if not vals:
            return default
        raw = sum(vals) / len(vals) / 0.0348
        # Snap common metric-rounded weights (0.035 mm -> 1.0 oz, 0.070 mm -> 2.0 oz, 0.0175 mm -> 0.5 oz)
        for std in (0.5, 1.0, 1.5, 2.0, 3.0, 4.0):
            if abs(raw - std) / std <= 0.05:
                return std
        return round(raw, 2)
    return [_oz(outer, 1.0), _oz(inner, _oz(outer, 0.5) if not inner else 0.5)]


def _candidate_hint(cn: ComponentNode) -> str:
    """Hint possible block role from symbol/pin types/description first (never guess blocks)."""
    txt = f"{cn.sym} {cn.about} {cn.value}".lower()
    pins = {p.fn.upper() for p in cn.pins.values() if p.fn}
    if re.search(r"boost|step-?up", txt) and any(re.fullmatch(r"(SW|LX|PH)\d?", f) for f in pins):
        return "boost"
    if re.search(r"mosfet|pmos|nmos|efuse|load.?switch", txt) or ({"G", "D", "S"} <= pins):
        return "switch"
    if re.search(r"\bled\b", txt) and cn.is_a("D"):
        return "led"
    if re.search(r"bridge|driver|half.?bridge", txt) or any("GH" in f or "GL" in f for f in pins):
        return "bridge/driver"
    return ""


INPUT_NAME = re.compile(r"V?BAT|V?IN\b|VIN|VBUS|USB_?5V|DC_?IN|SUPPLY|MAINS?|PV|AKU|(?<![\w.])\+?\d+V\d?(_IN)?$", re.I)


def _draft_inputs(g: BoardGraph) -> dict[str, str]:
    """{net: connector} for nets that look like a board input: on a connector, and named like one."""
    out = {}
    for name, nn in g.nets.items():
        refs = [t.ref for t in nn.terminals if g.nodes[t.ref].is_a("(J|P|CN|CON|X|TB)")]
        if refs and not nn.is_gnd and INPUT_NAME.search(nn.short_name) and not re.search(r"SENS|_OK|EN$|DET|-$", nn.short_name, re.I):
            out[name] = min(refs, key=lambda r: (len(g.nodes[r].pins), r))  # a single power terminal before a signal connector
    return out


def _steps_from_input(g: BoardGraph) -> dict[str, int]:
    """How many fuses, diodes, transistors, chokes, and shunts lie between a net and the nearest input connector."""
    steps = dict.fromkeys(_draft_inputs(g), 0)
    todo = list(steps)
    while todo:
        net = todo.pop(0)
        for t in g.nets[net].terminals:
            cn = g.nodes[t.ref]
            legs = {p.net for p in cn.pins.values() if not re.fullmatch(r"G\d?|GATE", p.fn, re.I)}
            if len(legs) == 2 and (cn.is_a("(F|Q|D|L|FB)") or (cn.is_a("R") and (ohms(cn.value) or 1.0) <= 0.1)):
                for far in legs - set(steps):
                    if not g.is_gnd_net(far):
                        steps[far] = steps[net] + 1
                        todo.append(far)
    return steps


def is_active(g: BoardGraph, ref: str) -> bool:
    return bool(ACTIVE_REF_RE.match(ref)) or g.nodes[ref].letter in ("U", "Q", "L", "F", "K")


def _draft_power_path(g: BoardGraph, draft_net: Any, taken: set[str], returns: set[str], fed: list[str]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Blocks for the parts that carry the supply onward: (block, limits to fill). Direction is away from the input connectors."""
    found: list[tuple[dict[str, Any], dict[str, Any]]] = []
    todo = list(dict.fromkeys([*_draft_inputs(g), *fed]))
    seen = set(todo)
    power_pin = lambda net: any(t.kicad_type.startswith("power") for t in g.nets[net].terminals) or any(g.nodes[t.ref].is_a("(J|P|CN|CON|X|TB)") for t in g.nets[net].terminals)
    while todo:
        net = todo.pop(0)
        for t in g.nets[net].terminals:
            cn = g.nodes[t.ref]
            legs = {p.net for p in cn.pins.values() if not re.fullmatch(r"G\d?|GATE", p.fn, re.I)}
            if cn.ref in taken or any(cn.ref in (*g.twins(b), b.get("l")) for b, _ in found) or len(legs) != 2 or net not in legs or any(g.is_gnd_net(n) or n in returns for n in legs):  # reached by its gate, it carries nothing onward
                continue
            far = next(n for n in legs if n != net)
            tvs = re.search(r"SM[ABCDF]J|SMF|TVS|P[46]SM|zener|ESD", f"{cn.value} {cn.about}", re.I)
            base = {"stage": "schematic", "in": draft_net(net), "out": draft_net(far)}
            gate = cn.pin_net(r"G\d?|GATE")
            if cn.is_a("Q") and fet_type(g.rules, cn.ref) == "P" and gate and cn.pin_net(r"D\d?|DRAIN") == net and (g.nets[gate].is_supply or any(
                    g.nodes[q.ref].is_a("R") and any(g.is_gnd_net(x) for x in g.nodes[q.ref].other_nets(gate)) for q in g.nets[gate].terminals)):
                # its body diode points the way the current goes: reverse-polarity protection or the battery side of a power path, no switch
                found.append(({"name": f"{cn.ref} {cn.value}", "type": "series", **base, "part": cn.ref}, {**_blank_limits("series"), "r_mohm": None, "p_max_w": None}))
            elif cn.is_a("Q") and (power_pin(far) or any(g.nodes[q.ref].is_a("Q") and q.ref != cn.ref for q in g.nets[far].terminals if q.fn in ("D", "S"))):
                group = sorted((r for r, c in g.nodes.items() if c.is_a("Q") and {p.net for p in c.pins.values() if not re.fullmatch(r"G\d?|GATE", p.fn, re.I)} == legs), key=lambda r: int(re.sub(r"\D", "", r) or 0))
                blk = {"name": f"{'/'.join(group)} {cn.value}", "type": "switch", **base, "part": group[0], **({"parallel": group[1:]} if len(group) > 1 else {})}
                found.append((blk, {**_blank_limits("switch"), "i_max_a": None, "vgs_max": None}))
            elif cn.is_a("D") and not tvs and cn.pin_net(r"A\d?") == net and power_pin(far):
                found.append(({"name": f"{cn.ref} {cn.value}", "type": "series", **base, "part": cn.ref}, {**_blank_limits("series"), "vf_v": None, "tj_max": None, "rth_ja": None}))
            elif cn.is_a("R") and (rv := ohms(cn.value)) is not None and rv <= 0.1:
                found.append(({"name": f"{cn.ref} shunt", "type": "series", **base, "part": cn.ref}, {**_blank_limits("series"), "r_mohm": round(rv * 1e3, 4), "p_max_w": None}))
            elif (cn.is_a("FB") or cn.is_a("L") and re.search(r"ferrite|bead", f"{cn.value} {cn.about}", re.I)) and power_pin(far):  # a bead has an impedance and no inductance to calculate with
                found.append(({"name": f"{cn.ref} {cn.value}", "type": "series", **base, "part": cn.ref}, {**_blank_limits("series"), "r_mohm": None, "p_max_w": None}))
            elif cn.is_a("L") and power_pin(far):
                found.append(({"name": f"{cn.ref} {cn.value}", "type": "filter", **base, "l": cn.ref}, _blank_limits("filter")))
            else:
                continue
            if far not in seen:
                seen.add(far)
                todo.append(far)
    return found


def _draft_bridges(g: BoardGraph) -> list[tuple[str, str, str, str]]:
    """(rail, phase, upper transistor, lower transistor) of every half-bridge: one net that is the far end of the upper and the near end of the lower one."""
    found: dict[tuple[str, str], tuple[list[str], list[str]]] = {}
    legs = {r: (cn.pin_net(r"D\d?|DRAIN"), cn.pin_net(r"S\d?|SOURCE")) for r, cn in g.nodes.items() if cn.is_a("Q")}

    def to_ground(net: str) -> bool:
        return g.is_gnd_net(net) or any(g.nodes[t.ref].is_a("R") and (v := ohms(g.nodes[t.ref].value)) is not None and v <= 0.1 and any(g.is_gnd_net(x) for x in g.nodes[t.ref].other_nets(net)) for t in g.nets[net].terminals)

    for low, (phase, foot) in legs.items():
        if not phase or not foot or g.is_gnd_net(phase) or not to_ground(foot) or any(g.nodes[t.ref].is_a("L") for t in g.nets[phase].terminals):
            continue  # with a coil on the middle it is the power stage of a converter
        for high, (d, s) in legs.items():
            rail = d if s == phase else s if d == phase and fet_type(g.rules, high) == "P" else None
            if high != low and rail and rail != phase and not g.is_gnd_net(rail) and (g.nets[rail].is_supply or INPUT_NAME.search(g.nets[rail].short_name)) and not re.search(r"SENS|DET|_OK|EN$", g.nets[rail].short_name, re.I):
                up, down = found.setdefault((rail, phase), ([], []))
                up += [high] * (high not in up)
                down += [low] * (low not in down)
    by_number = lambda r: int(re.sub(r"\D", "", r) or 0)
    return sorted(((rail, phase, h, x) for (rail, phase), (up, down) in found.items() for h, x in zip(sorted(up, key=by_number), sorted(down, key=by_number))), key=lambda p: (p[0], by_number(p[2])))  # transistors in parallel become pairs of their own, each with its share of the current


def cmd_draft(args: argparse.Namespace) -> int:
    net_path = Path(args.netlist)
    out_path = Path(args.out)
    if out_path.exists() and not args.force:
        raise Uncheckable(f"{out_path} exists; use --force to overwrite")
    g = BoardGraph(net_path)
    g.rules = Netlist(str(net_path))
    draft_net = lambda full: full if len(g._short_index[g.nets[full].short_name]) > 1 else g.nets[full].short_name
    nodes_spec: dict[str, Any] = {}
    blocks: list[dict[str, Any]] = []
    nets_spec: dict[str, Any] = {}
    taken: set[str] = set()

    # 1. Detect buck and linear regulators
    for ref in sorted(g.nodes):
        cn = g.nodes[ref]
        if not cn.is_a("U"):
            continue
        vin = cn.pin_net(r"P?V?IN\d?|PVIN|VI") or cn.pin_net(r"VCC") or ""  # VCC of a buck is often the output of its own small regulator
        hit = g.coil_of({"type": "buck", "ic": ref})
        vout = cn.pin_net(r"V?OUT\d?|VO")
        if rails := guess_rails(g, ref):
            blk = {"name": f"{ref} {cn.value}", "type": "buck_boost", "stage": "schematic", "ic": ref, "in": draft_net(rails[0]), "out": draft_net(rails[1])}
            leg = buck_boost_legs(g, blk)
            blocks.append(blk)
            nodes_spec[ref] = {"kind": "regulator_buck_boost", "source": "", "limits": {**_blank_limits(chip_role(leg)), "vref": None}, "pin_specs": {}}
            nodes_spec[leg["coil"]] = {"kind": "inductor", "source": "", "limits": _blank_limits("inductor"), "pin_specs": {}}
            for r in transistors(leg):
                nodes_spec[r] = {"kind": "mosfet_n", "source": "", "limits": {**_blank_limits("half_bridge"), "vgs_max": None}, "pin_specs": {}}
            taken |= {ref, leg["coil"], *transistors(leg)}
            for net in (blk["in"], blk["out"]):
                nets_spec.setdefault(net, {"class": "power_rail", "v_range": None})
        elif hit and vin and not g.is_gnd_net(hit[2]):
            in_s, out_s = draft_net(vin), draft_net(hit[2])
            blocks.append({
                "name": f"{ref} {cn.value}", "type": "buck", "stage": "schematic",
                "ic": ref, "in": in_s, "out": out_s,
                "ports": [{"net": in_s, "dir": "in", "v_range": None}, {"net": out_s, "dir": "out", "v_range": None}],
            })
            nodes_spec[ref] = {"kind": "regulator_buck", "source": "", "limits": {**_blank_limits("buck"), "vref": None}, "pin_specs": {}}
            nodes_spec[hit[0]] = {"kind": "inductor", "source": "", "limits": _blank_limits("inductor"), "pin_specs": {}}
            taken |= {ref, hit[0]}
            if free := g.freewheel(blocks[-1]):  # leave rds_ls_mohm empty when this diode does the work of the lower transistor
                nodes_spec[free] = {"kind": "diode", "source": "", "limits": {"vf_v": None, "i_max_a": None, "v_abs_max": None}, "pin_specs": {}}
                taken.add(free)
            nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})
            nets_spec.setdefault(out_s, {"class": "power_rail", "v_range": None})
        elif vout and vin and vin != vout and re.search(r"regul|LDO|linear", cn.about, re.I):
            in_s, out_s = draft_net(vin), draft_net(vout)
            blocks.append({
                "name": f"{ref} {cn.value}", "type": "linear", "stage": "schematic",
                "ic": ref, "in": in_s, "out": out_s,
                "ports": [{"net": in_s, "dir": "in", "v_range": None}, {"net": out_s, "dir": "out", "v_range": None}],
            })
            nodes_spec[ref] = {"kind": "regulator_linear", "source": "", "limits": _blank_limits("linear"), "pin_specs": {}}
            taken.add(ref)
            nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})
            nets_spec.setdefault(out_s, {"class": "power_rail", "v_range": None})

    # 2. Detect fuses (series)
    steps = _steps_from_input(g)
    for ref in sorted(g.nodes):
        cn = g.nodes[ref]
        if cn.is_a("F") and cn.ends:
            a, b = (p.net for p in cn.pins.values())
            if a in steps and b in steps and steps[a] != steps[b]:
                a, b = sorted((a, b), key=steps.get)
            elif draft_net(a) in {blk["in"] for blk in blocks if blk.get("type") != "series"}:
                a, b = b, a
            in_s, out_s = draft_net(a), draft_net(b)
            blocks.append({"name": f"{ref} fuse", "type": "series", "stage": "schematic", "part": ref, "in": in_s, "out": out_s})
            nodes_spec[ref] = {"kind": "fuse", "source": "", "limits": {**_blank_limits("series"), "r_mohm": None, "p_max_w": None}, "pin_specs": {}}
            taken.add(ref)
            nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})
            nets_spec.setdefault(out_s, {"class": "power_rail", "v_range": None})

    rows: dict[tuple[str, str], dict[str, list[tuple[str, str]]]] = defaultdict(lambda: defaultdict(list))
    for rail, phase, high, low in _draft_bridges(g):
        rows[rail, g.nodes[high].value][phase].append((high, low))
    for (rail, _), phases in rows.items():
        three = len(phases) == 3 and len({len(p) for p in phases.values()}) == 1  # with transistors in parallel: one three-phase bridge per set
        for group in list(map(list, zip(*phases.values()))) if three else [[p] for pairs in phases.values() for p in pairs]:
            highs, lows = [h for h, _ in group], [x for _, x in group]
            blk = {"name": f"bridge {'/'.join(highs)}", "type": "three_phase_bridge" if three else "half_bridge", "stage": "schematic", "in": draft_net(rail),
                   **({"high_fets": highs, "low_fets": lows} if three else {"high": highs[0], "low": lows[0]}), "current_a": None, "bus_current_a": None, "fsw_khz": None, "source": ""}
            blocks.append(blk)
            for r in (*highs, *lows):
                nodes_spec[r] = {"kind": "mosfet_p" if fet_type(g.rules, r) == "P" else "mosfet_n", "source": "", "limits": {**_blank_limits(blk["type"]), "vgs_max": None}, "pin_specs": {}}
                taken.add(r)
            nets_spec.setdefault(draft_net(rail), {"class": "power_rail", "v_range": None})

    # 3. Follow the power from the input connectors through diodes, transistors, shunts, and beads
    grounds = sorted({draft_net(far) for n, nn in g.nets.items() if nn.is_gnd for t in nn.terminals
                      if g.nodes[t.ref].is_a("R") and (rv := ohms(g.nodes[t.ref].value)) is not None and 0 < rv <= 0.02
                      for far in g.nodes[t.ref].other_nets(n) if not g.nets[far].is_gnd and any(g.nodes[q.ref].is_a("(J|P|CN|CON|X|TB)") for q in g.nets[far].terminals)})
    for blk, limits in _draft_power_path(g, draft_net, taken, {g.resolve_net(x) for x in grounds}, [g.resolve_net(x["out"]) for x in blocks if x.get("out")]):
        blocks.append(blk)
        for r in g.twins(blk) or [blk["l"]]:
            nodes_spec[r] = {"kind": {"Q": "mosfet_p" if fet_type(g.rules, r) == "P" else "mosfet_n", "D": "diode", "L": "inductor"}.get(g.nodes[r].letter or r[0], "other"), "source": "", "limits": dict(limits), "pin_specs": {}}
            taken.add(r)
        for side in ("in", "out"):
            nets_spec.setdefault(blk[side], {"class": "power_rail", "v_range": None})

    # Detect TVS clamps on known rails
    for ref in sorted(g.nodes):
        cn = g.nodes[ref]
        if cn.is_a("D") and re.search(r"SMAJ|SMBJ|SMCJ|SMDJ|SMF|TVS|P6SMB|P4SMA", f"{cn.value} {cn.about}", re.I):
            pin_nets = [p.net for p in cn.pins.values()]
            non_gnd = [n for n in pin_nets if not g.is_gnd_net(n) and draft_net(n) not in grounds]
            if len(non_gnd) == 1:
                in_s = draft_net(non_gnd[0])
                behind = {non_gnd[0]} | {g.resolve_net(x["out"]) for x in blocks if x.get("type") in ("series", "filter") and x["in"] == in_s}
                guard = sorted({t.ref for n in behind for t in g.nets[n].terminals if g.nodes[t.ref].is_a("Q") or (g.nodes[t.ref].is_a("U") and (t.kicad_type.startswith("power_in") or re.fullmatch(r"(?!.*(?:SENS|MON|MODE|_PG|_OK|_EN))([ADP]?V(DD|CC)|P?V(M|IN|DRAIN|BAT|SUP|PP|BUS))\w*|VS(\+|[12AB])?", t.fn, re.I)))})
                blocks.append({"name": f"{ref} {cn.value}", "type": "clamp", "stage": "schematic", "part": ref, "in": in_s, "protects": guard})
                nodes_spec[ref] = {"kind": "tvs", "source": "", "limits": _blank_limits("clamp"), "pin_specs": {}}
                taken.add(ref)
                nets_spec.setdefault(in_s, {"class": "power_rail", "v_range": None})

    seen_names: Counter[str] = Counter()
    for blk in blocks:  # a bead or an inductor can lie in more than one path
        seen_names[blk["name"]] += 1
        if seen_names[blk["name"]] > 1:
            blk["name"] += f" ({blk['in']})"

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
    remaining = sorted(r for r in g.nodes if is_active(g, r) and r not in taken)
    by_sheet: dict[str, list[str]] = defaultdict(list)
    hints: list[str] = []
    for r in remaining:
        by_sheet[g.nodes[r].sheet].append(r)
        if h := _candidate_hint(g.nodes[r]):
            hints.append(f"{r} (looks like {h})")

    more_nodes, lines, formulas = draft_design(g)
    for ref, blank in more_nodes.items():
        have = nodes_spec.setdefault(ref, blank)
        if "i2c_addr" in blank:
            have.setdefault("i2c_addr", None)
    for net in lines:
        nets_spec.setdefault(draft_net(net), {})["reset"] = None
    spec = {
        "schema_version": SCHEMA_VERSION,
        "board": net_path.stem,
        "ambient_c": None,
        "copper_oz": _draft_stackup_oz(args.board),
        **({"grounds": grounds} if grounds else {}),
        "supplies": {draft_net(n): {"connector": r, "v_range": None, "i_max_a": None} for n, r in _draft_inputs(g).items() if draft_net(n) in nets_spec and draft_net(n) not in {x.get("out") for x in blocks}},
        "nets": nets_spec,
        "nodes": nodes_spec,
        "blocks": blocks,
        "formulas": formulas,
        "fmea_targets": [],
        "accepted_assumptions": [],
        "evidence": {},
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    dnp_note = f", {len(g.unfitted)} DNP excluded" if g.unfitted else ""
    print(f"DRAFT: {len(g.nodes)} components{dnp_note}, {len(g.nets)} nets -> {len(blocks)} blocks, {len(nodes_spec)} nodes to fill -> {out_path}")
    if remaining:
        summary = ", ".join(f"{sh}: {len(rs)}" for sh, rs in sorted(by_sheet.items()))
        print(f"UNPLACED active parts ({len(remaining)}): {summary}")
        print(f"  sample: {', '.join(remaining[:18])}{' ...' if len(remaining) > 18 else ''}")
        if hints:
            print(f"  candidates (unplaced, not guessed): {', '.join(hints[:12])}{' ...' if len(hints) > 12 else ''}")
    print("Fill ambient_c, supplies, net v_range, reset levels, node datasheet limits + source, and your hand calculations under formulas, and add blocks for unplaced parts before running check.")
    return 0


def cmd_import_blocks(args: argparse.Namespace) -> int:
    """Convert a blocks.json of skill version 1.2 into board-graph.json format losslessly."""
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

from bg_checks import check_c2_interface, check_c3_kcl_solver, check_c4_stress, solve_power_network  # noqa: F401 (also used by the tests)
from bg_design import check_c8_design, draft_design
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
    "c8": "c8_design",
    "open": "open_questions",
}


def operating_point(g: BoardGraph) -> dict[str, Any]:
    """Solved voltages, currents, copper, losses, and temperatures, so a reader does not have to parse sentences."""
    sol = getattr(g, "solution", {}) or {}
    corners = list((sol.get("corners") or {}).values())
    nets: dict[str, Any] = {}
    for net in sorted({n for c in corners for n in c["volts"]}):
        v = [c["volts"][net] for c in corners if net in c["volts"]]
        nets[net] = {"v": [round(min(v), 4), round(max(v), 4)], "i_a": round(max(c["amps"].get(net, 0.0) for c in corners), 4),
                     "i_peak_a": round(sol.get("amps_peak", {}).get(net, 0.0), 4), "r_cu_mohm": g.nets[net].parasitics.get("r_mohm_total")}
    return {"nets": nets, "parts": {r: {"tj_c": round(t, 1), "loss_w": round(w, 4)} for r, (t, w, _) in sorted(getattr(g, "junctions", {}).items())}}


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
    if "c3" not in requested and {"c4", "c5", "c7"} & set(requested):  # they use its currents: its failure is theirs
        c3 = check_c3_kcl_solver(g, target_block=args.block)
        if c3.verdict not in ("PASS", "REVIEW"):
            summaries.append(c3)
    if "c4" in requested:
        summaries.append(check_c4_stress(g, target_block=args.block))
    if "c5" in requested:
        summaries.append(check_c5_dynamics_spice(g, target_block=args.block, allow_no_spice=args.allow_no_spice))
    if "c7" in requested:
        summaries.append(check_c7_pcb_and_fmea(g, board_path=args.board, target_block=args.block))
    if "c6" in requested and args.block and args.checks:
        raise Uncheckable("c6 solves the whole board; run it without --block")
    if "c6" in requested and not args.block:  # after C7, so the copper it measured heats the board too; printed in order
        c6 = check_c6_electro_thermal(g, include_copper=bool(args.board))
        summaries.insert(next((i for i, s in enumerate(summaries) if s.check == "c7_pcb_and_fmea"), len(summaries)), c6)
    if "c8" in requested:
        if "c3" not in requested and "c3" not in {s.check[:2] for s in summaries}:
            check_c3_kcl_solver(g, target_block=args.block)  # its divider voltages are needed
        summaries.append(check_c8_design(g, target_block=args.block))
    if "open" in requested:
        summaries.append(check_open_questions(g, target_block=args.block))

    # Print structured report
    for s in summaries:
        print(f"[{s.verdict:<11}] {s.title} | {s.coverage}")
        for f in s.findings:
            print(f"  {f.level:<11} [{f.rule}] ({f.scope}) {f.text}")

    accepted = g.spec.get("accepted_assumptions") or []
    unread = [a for a in g.assumed if a not in accepted]
    if g.assumed:
        print("ASSUMED (replace with datasheet values, or list the id under accepted_assumptions):")
        for key, text in g.assumed.items():
            print(f"  - [{key}] {text}" + ("" if key in unread else " (accepted)"))
    not_run = [c for c in AVAILABLE_CHECKS if c not in requested or (args.block and c == "c6")]
    if not_run or args.block:
        print("PARTIAL RUN: " + (f"only block '{args.block}'; whole-board current, heat, and coverage not judged; " if args.block else "") + f"not run: {', '.join(not_run) or 'none'}")

    verdicts = {s.verdict for s in summaries}
    if "FAIL" in verdicts:
        rc = 1
    elif "UNCHECKABLE" in verdicts:
        rc = 2
    elif not summaries:
        rc = 2
    elif args.strict and ("REVIEW" in verdicts or unread):
        rc = 2
    else:
        rc = 0

    counts = {lv: sum(f.level == lv for s in summaries for f in s.findings)
              for lv in ("VIOLATION", "UNCHECKABLE", "MISSING", "REVIEW")}
    print(f"GRAPH VERDICT (rc={rc}): {len(summaries)} check(s) | "
          f"violations={counts['VIOLATION']} | uncheckable={counts['UNCHECKABLE']} | "
          f"missing={counts['MISSING']} | review={counts['REVIEW']} | unaccepted assumptions={len(unread)}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "verdict": rc,
            "scope": args.block or "whole_board",
            "not_run": not_run,
            "assumed": g.assumed,
            "unaccepted_assumptions": unread,
            "todo": [f"[{f.rule}] ({f.scope}) {f.text}" for s in summaries for f in s.findings if f.level in ("MISSING", "UNCHECKABLE")],
            "operating_point": operating_point(g),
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
    p_d.add_argument("--board", help="Optional .kicad_pcb to prefill copper_oz from stackup")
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
    p_c.add_argument("--strict", action="store_true", help="Release gate: REVIEW findings and unaccepted assumptions also return 2")
    p_c.add_argument("--allow-no-spice", action="store_true", help="Downgrade missing libngspice from UNCHECKABLE to REVIEW")
    p_c.add_argument("--out", help="Write JSON report")
    p_c.set_defaults(func=cmd_check)

    args = ap.parse_args()
    try:
        return args.func(args)
    except KeyError as exc:
        print(f"UNCHECKABLE: the board graph has no field or part {exc}, and a check needs it")
        return 2
    except (Uncheckable, OSError, ValueError, TypeError, ArithmeticError) as exc:
        print(f"UNCHECKABLE: {exc if isinstance(exc, (Uncheckable, OSError)) else repr(exc)}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
