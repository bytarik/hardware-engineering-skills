#!/usr/bin/env python3
"""Walk a design block by block: part limits -> blocks -> current tree -> calculations -> copper paths (stdlib only, EXPERIMENTAL).

  block_check.py draft netlist.xml --out design/blocks.json          find the blocks, leave every datasheet value null
  block_check.py check design/blocks.json netlist.xml [--board board.kicad_pcb] [--write-copper design/copper.json] [--out report.json]

R, C, and L values, the feedback divider, the switch node, and the copper paths come from the netlist, never from typing.
Each step needs the one before it: a block without part limits is UNCHECKABLE, and so is everything that feeds it.
Every default the script had to use is printed as ASSUMED. Schema and formulas: assets/blocks-schema.md.
Exit codes: 0 every block answered and inside limits | 1 violation | 2 something is missing (never a pass).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from netlist_rules import Netlist, Uncheckable, is_ground, ohms, short
from pcb_calc import ipc2221_current

# Questions each block must answer. The script computes what it can; the rest needs an evidence file or a reasoned "NA: ...".
TOPICS = {
    "buck": ("current", "heat", "ripple", "stability"),
    "linear": ("current", "heat", "stability"),
    "series": ("current", "heat"),
    "switch": ("current", "heat", "turn-off"),
    "half_bridge": ("current", "heat", "turn-off"),
    "filter": ("damping",),
    "clamp": ("clamping",),
    "load": ("current",),
    "other": (),
}
# Asked once per board: no formula here covers them.
BOARD_TOPICS = {
    "fault": "open/short sweep of protection and power parts",
    "startup": "inrush, hot-plug overshoot, rail sequence, back-feed",
    "protection": "fuse, clamp, and FET energy (I2t, SOA) during a short",
}
# Part limits a calculation cannot do without.
NEEDS = {
    "buck": ("vin_min", "vin_max", "iout_max", "ilim_min", "fsw_khz", "rds_hs_mohm", "rds_ls_mohm", "tj_max", "rth_ja"),
    "inductor": ("isat_a", "irms_a", "dcr_mohm"),
    "linear": ("vin_max", "vdo_v", "iout_max", "tj_max", "rth_ja"),
    "series": ("i_max_a",),
    "switch": ("vds_max", "rds_hot_mohm", "tj_max", "rth_ja"),
    "half_bridge": ("vds_max", "rds_hot_mohm", "t_on_ns", "t_off_ns", "qg_nc", "tj_max", "rth_ja"),
    "clamp": ("vrwm", "vc_max"),
    "filter": ("dcr_mohm", "isat_a", "irms_a"),
}
ACTIVE = re.compile(r"(U|IC|Q|L|F|K|T|PS|VR|RT|PTC|TVS|MOV)\d")
# Usual chip-resistor ratings: power at 70 C (W) and working voltage (V).
CHIP = {"01005": (0.031, 15), "0201": (0.05, 25), "0402": (0.0625, 50), "0603": (0.1, 75), "0805": (0.125, 150), "1206": (0.25, 200), "1210": (0.5, 200), "2010": (0.75, 200), "2512": (1.0, 200)}
UNIT = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "\u00b5": 1e-6, "\u03bc": 1e-6, "m": 1e-3, "": 1.0}


def si(value: str, unit: str) -> float | None:
    """'2,2uF 100V' -> 2.2e-6, '4n7' -> 4.7e-9, '68uH 2A' -> 6.8e-5."""
    v = value.strip().replace(",", ".")
    if m := re.match(r"(\d+)([pnu\u00b5\u03bcm])(\d+)", v):
        return float(f"{m[1]}.{m[3]}") * UNIT[m[2]]
    if m := re.match(rf"(\d+(?:\.\d+)?)\s*([pnu\u00b5\u03bcm])(?:{unit})?(?![A-Za-z])", v):
        return float(m[1]) * UNIT[m[2]]
    return None


def pair(x: Any) -> tuple[float, float]:
    return (float(x[0]), float(x[-1])) if isinstance(x, (list, tuple)) else (float(x), float(x))


class Missing(Exception):
    pass


class Design:
    def __init__(self, spec: dict, net: Netlist, root: Path) -> None:
        self.s, self.n, self.root = spec, net, root
        self.blocks: list[dict] = spec["blocks"]
        self.parts: dict[str, dict] = spec.get("parts", {})
        self.volts: dict[str, Any] = spec.get("nets", {})
        self.lines: list[tuple[str, str, str, str]] = []  # level, block, topic, text
        self.answered: set[tuple[str, str]] = set()
        self.assumed: dict[str, None] = {}
        self.amps: dict[tuple[str, bool], float] = {}
        self.busy: set[str] = set()
        self.orphans = self.lost = 0
        self.ta = float(pair(spec["ambient_c"])[1])
        self.oz = pair(spec.get("copper_oz", [0, 0]))  # outer, inner

    # --- helpers
    def say(self, level: str, b: dict | None, topic: str, text: str, done: bool = True) -> None:
        name = b["name"] if b else "-"
        if (level, name, topic, text) not in self.lines:
            self.lines.append((level, name, topic, text))
        if done and b:
            self.answered.add((name, topic))

    def limit(self, b: dict, topic: str, what: str, value: float, maximum: float, unit: str, tight: float = 0.8) -> None:
        share = value / maximum if maximum > 0 else math.inf
        level = "VIOLATION" if share > 1 else "REVIEW" if share > tight else "OK"
        self.say(level, b, topic, f"{what} {value:.3g} {unit} of {maximum:.3g} {unit} ({100 * share:.0f}%)")

    def junction(self, b: dict, ref: str, watts: float, p: dict) -> None:
        tj = self.ta + watts * p["rth_ja"]
        self.assume("R_thJA is a datasheet-board value; the real figure depends on your copper (measure or simulate hot parts)")
        level = "VIOLATION" if tj > p["tj_max"] else "REVIEW" if tj > p["tj_max"] - 25 else "OK"
        self.say(level, b, "heat", f"{ref} loses {watts:.2f} W -> T_J {tj:.0f} C at {self.ta:g} C ambient (limit {p['tj_max']:g} C)")

    def assume(self, text: str) -> None:
        self.assumed[text] = None

    def v(self, net: str) -> tuple[float, float]:
        hit = self.volts.get(net, self.volts.get(short(net)))
        if hit is None:
            raise Missing(f"voltage range of net {short(net)}")
        lo, hi = pair(hit)
        if not 0 <= lo <= hi or hi == 0:
            raise Missing(f"usable voltage range of net {short(net)} (got {hit}; write [min, max], positive)")
        return lo, hi

    def data(self, ref: str, kind: str) -> dict:
        p = self.parts.get(ref) or {}
        lack = [k for k in NEEDS[kind] if p.get(k) is None] + ([] if str(p.get("source") or "").strip() else ["source"])
        if lack:
            raise Missing(f"{ref} ({self.n.value.get(ref, '?')}): {', '.join(lack)}")
        zero = [k for k in NEEDS[kind] if min(pair(p[k])) <= 0]  # a zero limit would hide the check, e.g. R_thJA = 0
        if zero:
            raise Missing(f"{ref}: {', '.join(zero)} must be above zero")
        return p

    def netname(self, name: str) -> str:
        if name in self.n.net:
            return name
        same = [n for n in self.n.net if short(n) == name]
        if len(same) != 1:
            raise Missing(f"net {name!r} " + ("is ambiguous" if same else "is not in the netlist"))
        return same[0]

    def pin_net(self, ref: str, pattern: str) -> str | None:
        return next((n for n, fn, _ in self.n.pins[ref].values() if re.fullmatch(pattern, fn, re.I)), None)

    def pins_on(self, ref: str, net: str) -> list[str]:
        return [f"{ref}.{pin}" for pin, (n, _, _) in self.n.pins[ref].items() if n == net]

    def members(self, b: dict) -> set[str]:
        found = {r for r in self.n.value for pat in b.get("parts", []) if fnmatch.fnmatchcase(r, pat)}
        found |= {b[k] for k in ("ic", "part", "l", "high", "low") if b.get(k)}
        if b["type"] == "buck" and (coil := self.coil(b)):
            found.add(coil[0])
        return found

    def coil(self, b: dict) -> tuple[str, str, str] | None:
        """Inductor on the switch pin: (ref, switch net, output net)."""
        sw = self.pin_net(b.get("ic", ""), r"(SW|LX|PH|PHASE|VSW)\d?")
        for ref, *_ in self.n.net.get(sw or "", []):
            if self.n.is_a(ref, "L"):
                return ref, sw, self.n.others(ref, sw)[0]
        return None

    # --- does the workbook describe the schematic that was really drawn?
    def agrees(self) -> None:
        """What a person typed is only a claim: compare it with pins and values in the netlist."""
        for b in self.blocks:
            ref = b.get("ic") or b.get("part") or b.get("l")
            if not ref or b["type"] in ("clamp", "other", "load", "half_bridge"):
                continue
            on = {n for n, _, _ in self.n.pins[ref].values()}
            ends = [("in", b["in"])] + ([("out", b["out"])] if b.get("out") and b["type"] != "buck" else [])
            for side, name in ends:
                if self.netname(name) not in on:
                    self.say("VIOLATION", b, "wiring", f"{ref} has no pin on {short(name)}, although the block says '{side}': its pins are on {', '.join(sorted({short(n) for n in on if not is_ground(n)})[:6])}", False)
            for side, pattern in (("in", r"P?V?IN\d?|PVIN"), ("out", r"V?OUT\d?")):  # an enable pin on the right net must not hide a wrong supply pin
                named = {n for n, fn, _ in self.n.pins[ref].values() if re.fullmatch(pattern, fn, re.I)}
                if named and b.get(side) and self.netname(b[side]) not in named and not (side == "out" and b["type"] == "buck") and self.netname(b[side]) in on:
                    self.say("VIOLATION", b, "wiring", f"{ref} {side}put pin is on {', '.join(sorted(short(n) for n in named))}, although the block says {short(b[side])}", False)
            for pin, (net, fn, _) in self.n.pins[ref].items():
                if b["type"] in ("buck", "linear", "series") and re.fullmatch(r"(EN|ENABLE|ON|SHDN|RUN|CE)\d?(/.*)?", fn, re.I) and is_ground(net):
                    self.say("VIOLATION", b, "wiring", f"{ref} pin {pin} ({fn}) is tied to ground: the output stays off (rename the pin ~{{{fn}}} if it is active-low)", False)
        for ref, p in self.parts.items():
            text = self.n.value.get(ref, "").replace(",", ".")
            for unit, keys in (("A", ("isat_a", "irms_a", "i_max_a")), ("V", ("vrwm",))):
                if m := re.search(rf"(?<![\w.])(\d+(?:\.\d+)?)\s*{unit}(?![A-Za-z])", text):
                    for k in keys:
                        if p.get(k) is not None and float(p[k]) > 1.05 * float(m[1]):
                            self.say("VIOLATION", None, "wiring", f"{ref}: {k} is given as {p[k]:g} {unit}, but the schematic value reads '{self.n.value[ref]}'")
        for ref, value in self.n.value.items():
            m = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*V(?![A-Za-z])", value.replace(",", "."))
            if not self.n.is_a(ref, "C") or len(self.n.pins[ref]) != 2 or not m:
                continue
            spans = []
            for net, _, _ in self.n.pins[ref].values():
                try:
                    spans.append((0.0, 0.0) if is_ground(net) else self.v(net))
                except Missing:
                    break
            if len(spans) == 2:
                volts = max(spans[0][1] - spans[1][0], spans[1][1] - spans[0][0])
                if volts > float(m[1]):
                    self.say("VIOLATION", None, "capacitor", f"{ref} {value}: up to {volts:g} V across a {m[1]} V part")

    # --- step 3: current tree, from the loads up; once for continuous and once for peak current
    def load_on(self, net: str, peak: bool = False) -> float:
        if (net, peak) in self.amps:
            return self.amps[net, peak]
        if net in self.busy:
            raise Missing(f"net {short(net)} feeds itself; check 'in' and 'out' of the blocks")
        self.busy.add(net)
        try:
            total = sum(self.drawn(b, peak) for b in self.blocks if b.get("in") and self.netname(b["in"]) == net)
        finally:
            self.busy.discard(net)
        self.amps[net, peak] = total
        return total

    def output(self, b: dict, peak: bool = False) -> float:
        """Block output current: everything connected downstream, or the stated design current if that is higher."""
        down = self.load_on(self.netname(b["out"]), peak) if b.get("out") else 0.0
        return max(down, float(b.get("current_a") or 0.0), float(b.get("peak_a") or 0.0) if peak else 0.0)

    def drawn(self, b: dict, peak: bool = False) -> float:
        kind = b["type"]
        if kind in ("clamp", "other"):
            return 0.0
        if kind == "half_bridge" or (kind in ("load", "switch") and not b.get("out")):
            amps = b.get("bus_current_a", b.get("current_a"))
            if amps is None or not str(b.get("source") or "").strip():
                raise Missing(f"block '{b['name']}': current_a and its source")
            return max(float(amps), float(b.get("peak_a") or 0.0)) if peak else float(amps)
        i = self.output(b, peak)
        if kind == "buck":
            lo, _ = self.v(b["in"])
            out = self.v(b["out"])[1]
            return (out * i + self.buck_loss(b, i, lo)[0] + i * i * self.data(self.coil_of(b)[0], "inductor")["dcr_mohm"] / 1e3) / lo
        return i + float((self.parts.get(b.get("ic", "")) or {}).get("iq_ma") or 0) / 1e3

    def coil_of(self, b: dict) -> tuple[str, str, str]:
        hit = self.coil(b)
        if not hit:
            raise Missing(f"block '{b['name']}': no inductor found on the switch pin of {b.get('ic')}")
        return hit

    # --- step 4: calculations per block type
    def buck_loss(self, b: dict, i: float, vin: float) -> tuple[float, float]:
        p, vout = self.data(b["ic"], "buck"), sum(self.v(b["out"])) / 2
        if p.get("efficiency"):
            self.assume(f"{b['ic']}: efficiency {p['efficiency']:g} holds at this input voltage and load")
            dcr = self.data(self.coil_of(b)[0], "inductor")["dcr_mohm"] / 1e3
            return max(0.0, vout * i * (1 / p["efficiency"] - 1) - i * i * dcr), vout / vin
        duty, hot = min(1.0, vout / vin), 1.0 if p.get("rds_is_hot") else 1.6
        if hot > 1:
            self.assume("R_DS(on) rises 1.6x from 25 C to hot")
        t_sw = p.get("t_sw_ns")
        if t_sw is None:
            t_sw = 20.0
            self.assume(f"{b['ic']}: 20 ns total switching transition (t_sw_ns), 30 ns dead time per edge")
        f = pair(p["fsw_khz"])[1] * 1e3
        cond = i * i * (duty * p["rds_hs_mohm"] + (1 - duty) * p["rds_ls_mohm"]) / 1e3 * hot
        c_sw = p.get("c_sw_pf")
        if c_sw is None:
            c_sw = 270.0
            self.assume(f"{b['ic']}: 270 pF equivalent switch-node capacitance (c_sw_pf)")
        # Checked against published efficiency curves of two regulators (12-72 V in): up to about 20% low, hence the margin.
        self.assume("estimated regulator loss carries a 25% margin; give 'efficiency' read from the datasheet curve to replace the estimate")
        switching = 0.5 * vin * i * t_sw * 1e-9 * f + 0.8 * i * 60e-9 * f + c_sw * 1e-12 * vin * vin * f
        return 1.25 * (cond + switching + vin * float(p.get("iq_ma") or 1.0) / 1e3), duty

    def coil_ripple(self, b: dict) -> tuple[float, float, float, float]:
        """Largest inductor ripple (A), nominal inductance, lowest and highest switching frequency (Hz)."""
        coil = self.coil_of(b)[0]
        q, ind = self.data(coil, "inductor"), si(self.n.value[coil], "H")
        if not ind:
            raise Missing(f"{coil}: inductance in value {self.n.value[coil]!r}")
        fmin, fmax = (f * 1e3 for f in pair(self.data(b["ic"], "buck")["fsw_khz"]))
        if fmin == fmax:
            fmin, fmax = 0.85 * fmin, 1.15 * fmax
            self.assume("switching frequency varies +/-15% when only one value is given")
        if q.get("tol") is None:
            self.assume("inductance is 20% low unless 'tol' is given")
        hi, vmax = self.v(b["in"])[1], self.v(b["out"])[1]
        return vmax * (1 - vmax / hi) / (ind * (1 - float(q.get("tol", 0.2))) * fmin) if hi > vmax else 0.0, ind, fmin, fmax

    def output_caps(self, b: dict, out: str) -> float:
        chosen = {r for r in self.members(b) if r.startswith("C")}
        total = 0.0
        for ref in sorted({r for r, *_ in self.n.net[out] if self.n.is_a(r, "C")}):
            if (chosen and ref not in chosen) or not any(is_ground(x) for x in self.n.others(ref, out)):
                continue
            own = (self.parts.get(ref) or {}).get("c_eff_uf")
            c = si(self.n.value[ref], "F")
            if own is not None and c and own * 1e-6 > 1.2 * c:
                raise Missing(f"{ref}: a believable c_eff_uf ({own:g} uF stated for a {self.n.value[ref]} part)")
            if own is not None:
                total += own * 1e-6
            elif c and c >= 1e-6:
                total += 0.3 * c
                self.assume("capacitors of 1 uF and more keep 30% of their value under DC bias (set c_eff_uf from the vendor curve)")
        return total

    def buck(self, b: dict) -> None:
        ic, p = b["ic"], self.data(b["ic"], "buck")
        coil, _, out = self.coil_of(b)
        if out != self.netname(b["out"]):
            self.say("VIOLATION", b, "current", f"{coil} ends on net {short(out)}, but the block says {short(b['out'])}", False)
        q, i, i_pk = self.data(coil, "inductor"), self.output(b), self.output(b, True)
        lo, hi = self.v(b["in"])
        vmin, vmax = self.v(b["out"])
        if lo < p["vin_min"] or hi > p["vin_max"]:
            self.say("VIOLATION", b, "current", f"{ic} input {lo:g}-{hi:g} V is outside {p['vin_min']:g}-{p['vin_max']:g} V", False)
        fb = self.pin_net(ic, r"V?(FB|ADJ|SENSE)\d?")
        vref = p.get("vref")
        if fb and fb != out and vref is None:
            raise Missing(f"{ic}: vref (its feedback pin is on a divider)")
        if fb and fb != out:
            top = [r for r, *_ in self.n.net[fb] if self.n.is_a(r, "R") and out in self.n.others(r, fb)]
            low = [r for r, *_ in self.n.net[fb] if self.n.is_a(r, "R") and any(is_ground(x) for x in self.n.others(r, fb))]
            if len(top) == 1 and len(low) == 1 and (r1 := ohms(self.n.value[top[0]])) and (r2 := ohms(self.n.value[low[0]])):
                tol = float(b.get("r_tol", 0.01))
                a, z = pair(vref)
                v1, v2 = a * (1 + r1 * (1 - tol) / (r2 * (1 + tol))), z * (1 + r1 * (1 + tol) / (r2 * (1 - tol)))
                bad = v1 < vmin or v2 > vmax
                self.say("VIOLATION" if bad else "OK", b, "output", f"{top[0]}/{low[0]} set {v1:.2f}-{v2:.2f} V; the net allows {vmin:g}-{vmax:g} V", False)
            elif not top and (other := sorted({short(x) for r, *_ in self.n.net[fb] if self.n.is_a(r, "R") for x in self.n.others(r, fb) if not is_ground(x) and self.netname(x) in {self.netname(q["out"]) for q in self.blocks if q.get("out")}})):
                self.say("VIOLATION", b, "output", f"{ic} regulates {short(out)}, but its feedback divider measures {', '.join(other)}", False)
            else:
                self.say("REVIEW", b, "output", f"feedback divider on {short(fb)} not recognised; check V_out by hand", False)
        en = self.pin_net(ic, r"(EN|ENABLE|RUN|SHDN|UVLO)\d?(/.*)?")
        up = [r for r, *_ in self.n.net.get(en or "", []) if self.n.is_a(r, "R") and self.netname(b["in"]) in self.n.others(r, en)]
        down = [r for r, *_ in self.n.net.get(en or "", []) if self.n.is_a(r, "R") and any(is_ground(x) for x in self.n.others(r, en))]
        if len(up) == 1 and len(down) == 1 and (r1 := ohms(self.n.value[up[0]])) and (r2 := ohms(self.n.value[down[0]])):
            if p.get("ven_rise_v") is None:
                raise Missing(f"{ic}: ven_rise_v (highest enable threshold; {up[0]}/{down[0]} set the start-up voltage)")
            start = pair(p["ven_rise_v"])[1] * (1 + r1 / r2)
            self.say("VIOLATION" if start > lo else "OK", b, "output", f"{up[0]}/{down[0]} let {ic} start at {start:.1f} V; the input can be as low as {lo:g} V", False)
        ripple, ind, fmin, fmax = self.coil_ripple(b)
        peak = i_pk + ripple / 2
        self.limit(b, "current", f"{ic} output", i, p["iout_max"], "A")
        self.limit(b, "current", f"{coil} peak vs guaranteed current limit of {ic}:", peak, p["ilim_min"], "A")
        self.limit(b, "current", f"{coil} peak vs saturation:", peak, q["isat_a"], "A")
        self.limit(b, "current", f"{coil} RMS", math.sqrt(i * i + ripple * ripple / 12), q["irms_a"], "A")
        if q["isat_a"] < p.get("ilim_max", 0):
            self.say("REVIEW", b, "current", f"{coil} saturates at {q['isat_a']:g} A, below the highest current limit {p['ilim_max']:g} A (output short)")
        if p.get("ton_min_ns") and vmin / hi / fmax * 1e9 < p["ton_min_ns"]:
            self.say("VIOLATION", b, "current", f"on-time {vmin / hi / fmax * 1e9:.0f} ns at {hi:g} V is below the minimum {p['ton_min_ns']:g} ns")
        if (1 - vmax / lo) / fmax * 1e9 < float(p.get("toff_min_ns") or 0) or vmax >= lo:
            self.say("VIOLATION", b, "current", f"{lo:g} V input leaves no off-time for {vmax:g} V output (dropout)")
        self.junction(b, ic, max(self.buck_loss(b, i, x)[0] for x in (lo, hi)), p)
        cout = self.output_caps(b, out)
        if not cout:
            self.say("VIOLATION", b, "ripple", f"no output capacitor of 1 uF or more on {short(out)}")
        else:
            limit = b.get("ripple_max_mv")
            if limit is None:
                limit = 10 * vmax
                self.assume("output ripple limit is 1% of the output voltage unless ripple_max_mv is given")
            self.limit(b, "ripple", f"{short(out)} capacitive ripple (ESR and spikes excluded)", 1e3 * ripple / (8 * fmin * cout), float(limit), "mV")
            f0 = 1 / (2 * math.pi * math.sqrt(ind * cout))
            self.say("INFO", b, "stability", f"output LC resonance {f0 / 1e3:.1f} kHz with {cout * 1e6:.0f} uF effective; this is not a phase-margin result", False)
        d = min(1.0, vmax / lo)
        worst = 0.5 if vmax / hi <= 0.5 <= d else min((d, vmax / hi), key=lambda x: abs(x - 0.5))
        rms = math.sqrt(worst * (1 - worst) * i * i + worst * ripple * ripple / 12)
        self.say("INFO", b, "current", f"input capacitors must carry {rms:.2f} A RMS", False)

    def linear(self, b: dict) -> None:
        p, i = self.data(b["ic"], "linear"), self.output(b)
        lo, hi = self.v(b["in"])
        vmin, vmax = self.v(b["out"])
        if hi > p["vin_max"]:
            self.say("VIOLATION", b, "current", f"{b['ic']} input {hi:g} V is above {p['vin_max']:g} V", False)
        i_pk = self.output(b, True)
        room, need = lo - vmax, float(p["vdo_v"])
        if p.get("cmos_pass"):  # only a resistive MOSFET pass element scales; bipolar dropout stays near its full value
            need *= i_pk / p["iout_max"]
        self.say("VIOLATION" if room < need else "OK", b, "current", f"{b['ic']} headroom {room:.2f} V, dropout {need:.2f} V at {i_pk:.2g} A", False)
        self.limit(b, "current", f"{b['ic']} output", self.output(b, True), p["iout_max"], "A")
        self.junction(b, b["ic"], (hi - vmin) * i, p)

    def series(self, b: dict) -> None:
        ref = b["part"]
        p, i = self.data(ref, "series"), self.output(b)
        self.limit(b, "current", f"{ref} ({self.n.value.get(ref, '')})", i, p["i_max_a"], "A")
        if p.get("vf_v") is None and p.get("r_mohm") is None:
            raise Missing(f"{ref}: vf_v or r_mohm")
        lo, _ = self.v(b["in"])
        i_pk = self.output(b, True)
        drop = float(p.get("vf_v") or 0) + i_pk * float(p.get("r_mohm") or 0) / 1e3
        if self.v(b["out"])[0] > lo - drop + 0.02:
            self.say("VIOLATION", b, "current", f"{short(b['out'])} is stated as {self.v(b['out'])[0]:g} V minimum, but {ref} leaves {lo - drop:.2f} V at {i_pk:.2g} A", False)
        watts = i * float(p.get("vf_v") or 0) + i * i * float(p.get("r_mohm") or 0) / 1e3
        if p.get("rth_ja") and p.get("tj_max"):
            self.junction(b, ref, watts, p)
        elif p.get("p_max_w"):
            self.limit(b, "heat", f"{ref} loss", watts, p["p_max_w"], "W", 0.5)
        else:
            raise Missing(f"{ref}: rth_ja + tj_max, or p_max_w")

    def fet(self, b: dict, ref: str, p: dict, watts: float) -> None:
        top = self.v(b["in"])[1] + float(b.get("overshoot_v") or 0)
        self.limit(b, "turn-off", f"{ref} V_DS" + ("" if b.get("overshoot_v") else " without ringing"), top, p["vds_max"], "V")
        if not b.get("overshoot_v"):
            self.answered.discard((b["name"], "turn-off"))  # the static voltage alone does not answer the question
        self.junction(b, ref, watts, p)

    def fet_loss(self, b: dict, ref: str) -> float:
        """Loss of one FET of a half bridge that carries the whole phase current."""
        p, i, f = self.data(ref, "half_bridge"), float(b["current_a"]), float(b["fsw_khz"])
        return i * i * p["rds_hot_mohm"] / 1e3 + 0.5 * self.v(b["in"])[1] * i * (p["t_on_ns"] + p["t_off_ns"]) * 1e-9 * f * 1e3

    def switch(self, b: dict) -> None:
        p, i = self.data(b["part"], "switch"), self.output(b)
        if p.get("i_max_a"):
            self.limit(b, "current", f"{b['part']}", i, p["i_max_a"], "A")
        else:
            self.say("INFO", b, "current", f"{b['part']} carries {i:.2f} A; judged by heat")
        self.fet(b, b["part"], p, i * i * p["rds_hot_mohm"] / 1e3)

    def half_bridge(self, b: dict) -> None:
        i, f = b.get("current_a"), b.get("fsw_khz")
        if i is None or f is None:
            raise Missing(f"block '{b['name']}': current_a (RMS phase current) and fsw_khz")
        gate = 0.0
        self.assume("bridge loss is a lower bound: reverse recovery, C_oss, and dead-time conduction are not included")
        self.assume("one bridge FET carries the whole phase current (stall or 100% duty)")
        dual = b["high"] == b["low"]  # two FETs in one package heat the same junction
        for ref in dict.fromkeys((b["high"], b["low"])):
            p = self.data(ref, "half_bridge")
            if p.get("i_max_a"):
                self.limit(b, "current", ref, i, p["i_max_a"], "A")
            loss = self.fet_loss(b, ref)
            self.fet(b, ref, p, loss * (2 if dual else 1))
            gate += p["qg_nc"] * 1e-9 * f * 1e3 * (2 if dual else 1)
        self.say("INFO", b, "current", f"phase {i:g} A RMS; gate supply needs {gate * 1e3:.1f} mA for this bridge")

    def filter(self, b: dict) -> None:
        p = self.data(b["l"], "filter")
        ind, out = si(self.n.value.get(b["l"], ""), "H"), self.netname(b["out"])
        cap = self.output_caps(b, out)
        if not ind or not cap:
            raise Missing(f"block '{b['name']}': inductance of {b['l']} and a capacitor of 1 uF or more on {short(out)}")
        i, i_pk, lo = self.load_on(out), self.load_on(out, True), self.v(b["out"])[0]
        if i_pk <= 0:
            raise Missing(f"block '{b['name']}': no load current on {short(out)}")
        self.limit(b, "current", f"{b['l']} RMS", i, p["irms_a"], "A")
        self.limit(b, "current", f"{b['l']} peak vs saturation:", i_pk, p["isat_a"], "A")
        # |Z_out| of L + DCR in parallel with C and an optional damping branch R_d + C_d, swept around resonance.
        r_l, r_d, c_d = p["dcr_mohm"] / 1e3, b.get("damping_ohm"), b.get("damping_c_uf")
        if (r_d is None) != (c_d is None):
            raise Missing(f"block '{b['name']}': damping_ohm and damping_c_uf belong together (series R-C across the output)")
        w0, peak = 1 / math.sqrt(ind * cap), 0.0
        for k in range(-300, 301):
            w = w0 * 10 ** (k / 200)
            y = 1 / complex(r_l, w * ind) + complex(0, w * cap)
            if r_d is not None:
                y += 1 / complex(float(r_d), -1 / (w * float(c_d) * 1e-6))
            peak = max(peak, 1 / abs(y))
        self.limit(b, "damping", f"filter peak impedance (resonance {w0 / 2 / math.pi / 1e3:.1f} kHz) vs converter input impedance", peak, lo / i_pk, "ohm", 0.5)

    def clamp(self, b: dict) -> None:
        p, hi = self.data(b["part"], "clamp"), self.v(b["in"])[1]
        self.say("VIOLATION" if p["vrwm"] < hi else "OK", b, "clamping", f"{b['part']} standoff {p['vrwm']:g} V, net reaches {hi:g} V", False)
        weak = [(self.parts.get(r, {}).get("v_abs_max"), r) for r in b.get("protects", [])]
        if not weak or any(x is None for x, _ in weak):
            raise Missing(f"block '{b['name']}': 'protects' list and v_abs_max of each part in it")
        v, ref = min(weak)
        self.say("VIOLATION" if p["vc_max"] > v else "OK", b, "clamping", f"clamps at {p['vc_max']:g} V; {ref} survives {v:g} V (add the connection's L x di/dt)")

    def load(self, b: dict) -> None:
        self.say("OK", b, "current", f"{self.drawn(b):.3g} A from {short(b['in'])} ({b.get('source')})")

    def other(self, b: dict) -> None:
        pass

    def tied(self, x: str, y: str) -> bool:
        """True when only series parts lie between two nets, so they move together."""
        group, grew = {x}, True
        while grew:
            grew = False
            for b in self.blocks:
                if b["type"] in ("series", "filter", "switch") and b.get("in") and b.get("out"):
                    a, z = self.netname(b["in"]), self.netname(b["out"])
                    if (a in group) != (z in group):
                        group |= {a, z}
                        grew = True
        return y in group

    # --- every resistor that touches a rail of known voltage
    def resistors(self) -> None:
        known = bounded = 0
        for ref in sorted(self.n.value):
            if not self.n.is_a(ref, "R") or len(self.n.pins[ref]) != 2:
                continue
            value, ends = ohms(self.n.value[ref]), [n for n, _, _ in self.n.pins[ref].values()]
            size = re.search(r"(?<!\d)(01005|0201|0402|0603|0805|1206|1210|2010|2512)(?!\d|Metric)", self.n.footprint[ref])
            if not value or value < 1 or ends[0] == ends[1]:
                continue  # jumpers and shunts belong to a series block
            spans = []
            for net in ends:
                try:
                    spans.append((0.0, 0.0) if is_ground(net) else self.v(net))
                except Missing:
                    spans.append(None)
            if spans.count(None) == 2 or not size:
                continue
            exact = None not in spans
            a, b = (x if x else (0.0, 0.0) for x in spans)  # unknown end: ground is the worst case for a positive rail
            volts = max(a[1] - b[0], b[1] - a[0])
            if exact and self.tied(*ends):  # a resistor across a diode, fuse, or switch sees only its drop
                volts = max(abs(a[0] - b[0]), abs(a[1] - b[1]))
            watts, (p_max, v_max) = volts * volts / value, CHIP[size[1]]
            p_max = float((self.parts.get(ref) or {}).get("p_max_w") or p_max)
            if self.ta > 70:
                p_max *= max(0.01, (155 - self.ta) / 85)  # usual linear derating from 70 C to 155 C
            known += exact
            bounded += not exact
            text = f"{ref} {self.n.value[ref]} {size[1]}: up to {volts:.3g} V, {1e3 * watts:.3g} mW (rated {v_max:g} V, {1e3 * p_max:.0f} mW)"
            if volts > v_max or watts > p_max:
                self.say("VIOLATION" if exact else "REVIEW", None, "resistor", text + ("" if exact else " if its other end can reach ground"))
            elif watts > 0.5 * p_max:
                self.say("REVIEW", None, "resistor", text)
        print(f"RESISTORS: {known} between known voltages and {bounded} bounded by one rail, of {sum(self.n.is_a(x, 'R') for x in self.n.value)}; shunts, jumpers, and pulse loads are not included")

    # --- the board as one circuit: voltages down, currents up, until both agree
    def whole(self) -> None:
        feeds = {self.netname(x) for x in self.s.get("supplies", {})}
        makers: dict[str, dict] = {}
        for b in self.blocks:
            if b.get("out"):
                makers.setdefault(self.netname(b["out"]), b)  # OR-ed feeds: the first one listed
        if not feeds:
            raise Missing("'supplies'")
        print("\nWHOLE BOARD (all blocks solved together, loads at their stated continuous current):")
        for corner in (0, 1):
            volts = {n: self.v(n)[corner] for n in feeds}
            amps: dict[str, float] = defaultdict(float)
            loss: dict[str, float] = {}
            for _ in range(200):
                before = dict(volts)
                for net, b in makers.items():
                    if net in feeds:
                        continue
                    i, p = amps[net], self.parts.get(b.get("part") or b.get("l") or "") or {}
                    if b["type"] in ("buck", "linear"):
                        volts[net] = sum(self.v(b["out"])) / 2
                    else:
                        ohm = float(p.get({"filter": "dcr_mohm", "switch": "rds_hot_mohm"}.get(b["type"], "r_mohm")) or 0) / 1e3
                        volts[net] = volts.get(self.netname(b["in"]), self.v(b["in"])[corner]) - float(p.get("vf_v") or 0) - i * ohm
                fresh: dict[str, float] = defaultdict(float)
                useful = 0.0
                for b in self.blocks:
                    if not b.get("in") or b["type"] in ("clamp", "other"):
                        continue
                    net = self.netname(b["in"])
                    vin = volts.get(net, self.v(b["in"])[corner])
                    if vin <= 0:
                        raise Missing(f"a working point: {short(net)} collapses at {'the lowest' if not corner else 'the highest'} input voltage")
                    if not b.get("out") or b["type"] == "half_bridge":
                        fresh[net] += (drawn := self.drawn(b))
                        if b["type"] == "half_bridge" and b.get("fsw_khz") and b.get("current_a"):
                            loss[b["name"]] = min(vin * drawn, self.fet_loss(b, b["high"]))  # one FET conducts at a time
                        elif b["type"] == "switch":
                            loss[b["name"]] = drawn * drawn * self.data(b["part"], "switch")["rds_hot_mohm"] / 1e3
                        useful += vin * drawn - loss.get(b["name"], 0.0)
                        continue
                    out = self.netname(b["out"])
                    i = amps[out] if makers.get(out) is b else 0.0
                    if b["type"] == "buck":
                        loss[b["name"]] = self.buck_loss(b, i, vin)[0] + i * i * self.data(self.coil_of(b)[0], "inductor")["dcr_mohm"] / 1e3
                        fresh[net] += (volts[out] * i + loss[b["name"]]) / vin
                    else:
                        extra = float((self.parts.get(b.get("ic", "")) or {}).get("iq_ma") or 0) / 1e3
                        loss[b["name"]] = (vin - volts[out]) * i + vin * extra
                        fresh[net] += i + extra
                change = max([abs(fresh[n] - amps[n]) for n in fresh] + [abs(volts[n] - before.get(n, 0)) for n in volts])
                amps = fresh
                if change < 1e-9:
                    break
            else:
                raise Missing("a stable working point: voltage and current do not converge (source too weak for the load?)")
            power = sum(volts[n] * amps[n] for n in feeds)
            gap = power - useful - sum(loss.values())
            hot = ", ".join(f"{k} {w:.2f} W" for k, w in sorted(loss.items(), key=lambda q: -q[1])[:4])
            print(f"  at {'lowest' if not corner else 'highest'} input: " + ", ".join(f"{short(n)} {volts[n]:g} V {amps[n]:.3f} A" for n in sorted(feeds)) + f" | in {power:.2f} W = loads {useful:.2f} W + losses {sum(loss.values()):.2f} W ({hot})")
            if abs(gap) > 0.001 * max(power, 1e-9):
                self.say("VIOLATION", None, "balance", f"power in and out differ by {gap:.3f} W: a block is wired into the tree twice or not at all")
            for net in makers:
                lo, hi = self.v(net)
                if not lo - 0.02 <= volts[net] <= hi + 0.02:
                    self.say("VIOLATION", None, "voltage", f"{short(net)} settles at {volts[net]:.2f} V, outside its stated {lo:g}-{hi:g} V")
            if self.s.get("enclosure_c_per_w"):
                inside = self.ta + sum(loss.values()) * float(self.s["enclosure_c_per_w"])
                self.say("INFO", None, "heat", f"losses of {sum(loss.values()):.2f} W raise the air inside to {inside:.0f} C; use this as ambient_c if it is higher")
        store = defaultdict(float)
        for ref, value in self.n.value.items():
            if self.n.is_a(ref, "C") and (c := si(value, "F")) and len(self.n.pins[ref]) == 2:
                ends = [n for n, _, _ in self.n.pins[ref].values()]
                if any(is_ground(x) for x in ends):
                    store[next((x for x in ends if not is_ground(x)), "")] += c
        for net in sorted(feeds):
            top = self.v(net)[1]
            joule = 0.5 * store[net] * top * top
            print(f"  hot-plug: {short(net)} has {store[net] * 1e6:.0f} uF nominal directly on the input, {joule:.3g} J at {top:g} V; " + ("limit the inrush (precharge or soft start)" if joule > 0.1 else f"with small ceramics the cable inductance can ring it towards {2 * top:g} V"))
        for b in self.blocks:
            t_ss = (self.parts.get(b.get("ic", "")) or {}).get("t_ss_ms")
            if b["type"] == "buck" and t_ss:
                net, p = self.netname(b["out"]), self.data(b["ic"], "buck")
                i = store[net] * self.v(net)[1] / (float(t_ss) / 1e3) + float(b.get("startup_load_a", self.output(b))) + self.coil_ripple(b)[0] / 2
                sat = self.data(self.coil_of(b)[0], "inductor")["isat_a"]
                top = min(p["ilim_min"], sat)
                text = f"start-up peak: {store[net] * 1e6:.0f} uF nominal in {t_ss:g} ms plus load and ripple:"
                if b.get("startup_load_a") is None and i > top:  # nominal capacitance and full load together are a pessimistic guess
                    self.say("REVIEW", b, "current", f"{text} {i:.3g} A of {top:.3g} A if the full load is on during the ramp (state startup_load_a to settle it)")
                else:
                    self.limit(b, "current", text, i, top, "A")

    # --- steps 1 and 2: is anything left out?
    def coverage(self) -> int:
        owner: dict[str, list[str]] = defaultdict(list)
        for b in self.blocks:
            for ref in self.members(b):
                owner[ref].append(b["name"])
        active = sorted((r for r in self.n.value if ACTIVE.match(r)), key=lambda r: (re.sub(r"\d", "", r), int(re.sub(r"\D", "", r) or 0)))
        # Diodes and beads count when they touch a rail of the tree: a forgotten clamp or catch diode is a power part.
        rails = {self.netname(b[k]) for b in self.blocks for k in ("in", "out") if b.get(k)}
        rails |= {hit[1] for b in self.blocks if b["type"] == "buck" and (hit := self.coil(b))}
        active += sorted(r for r in self.n.value if re.match(r"(D|FB)\d", r) and any(n in rails and not is_ground(n) for n, _, _ in self.n.pins[r].values()))
        out = [r for r in active if r not in owner]
        if out:
            print(f"MISSING {len(out)} active or power part(s) belong to no block: {', '.join(f'{r} ({self.n.value[r]})' for r in out[:12])}{' ...' if len(out) > 12 else ''}")
        twice = [f"{r} ({' + '.join(owner[r])})" for r in active if len({*owner[r]}) > 1 and not self.n.is_a(r, "U")]
        if twice:
            print(f"REVIEW listed in more than one block: {', '.join(twice[:8])}")
        # An IC powered from a rail in the tree but counted by no block on that rail makes every current above it too low.
        fed = {self.netname(b[k]) for b in self.blocks for k in ("in", "out") if b.get(k)}
        counted = {(r, self.netname(b[k])) for b in self.blocks for r in self.members(b) for k in ("in", "out") if b.get(k)}
        idle = {r for b in self.blocks if b["type"] == "other" for r in self.members(b)}
        lost = defaultdict(list)
        for ref in active:
            for net, _, typ in self.n.pins[ref].values():
                if typ.startswith("power_in") and net in fed and not is_ground(net) and (ref, net) not in counted and ref not in idle and ref not in lost[net]:
                    lost[net].append(ref)
        self.lost = len(lost)
        for net, refs in sorted(lost.items()):
            print(f"MISSING current of {', '.join(refs[:8])} on {short(net)}: the tree above this rail is too optimistic")
        makers = {self.netname(b["out"]) for b in self.blocks if b.get("out")} | {self.netname(x) for x in self.s.get("supplies", {})}
        orphan = sorted({short(self.netname(b["in"])) for b in self.blocks if b.get("in")} - {short(x) for x in makers})
        if orphan:
            print(f"MISSING what feeds {', '.join(orphan)}: add the block (diode, fuse, switch) or list the net under 'supplies'")
        self.orphans = len(orphan)
        plain = sum(r in idle and len({*owner[r]}) == 1 for r in active)
        print(f"COVERAGE: {len(active) - len(out)} of {len(active)} active or power parts are in a block" + (f"; {plain} of them only in an 'other' block, so nothing was calculated for them" if plain else ""))
        return len(out)

    # --- step 5: questions that need a person or a simulation
    def questions(self) -> tuple[int, int]:
        stated = missing = 0
        shared = self.s.get("evidence", {})
        for b in self.blocks:
            for topic in TOPICS[b["type"]]:
                if (b["name"], topic) in self.answered:
                    continue
                text = str(b.get("evidence", {}).get(topic) or "").strip()
                if re.match(r"NA:\s*\S.{9,}", text):
                    self.say("INFO", b, topic, f"not applicable: {text[3:].strip()}")
                elif text and (self.root / text).is_file() and (self.root / text).stat().st_size > 0:
                    stated += 1
                    self.say("STATED", b, topic, f"not computed here, see {text}")
                else:
                    missing += 1
                    self.say("MISSING", b, topic, f"evidence file not found: {text}" if text else "no calculation and no evidence")
        for topic, what in BOARD_TOPICS.items():
            text = str(shared.get(topic) or "").strip()
            if re.match(r"NA:\s*\S.{9,}", text):
                print(f"INFO board {topic}: not applicable: {text[3:].strip()}")
            elif text and (self.root / text).is_file() and (self.root / text).stat().st_size > 0:
                stated += 1
                print(f"STATED board {topic} ({what}): see {text}")
            else:
                missing += 1
                print(f"MISSING board {topic}: {what}" + (f"; file not found: {text}" if text else ""))
        return stated, missing

    # --- step 6: the copper that has to carry these currents
    def routes(self) -> list[tuple[dict | None, str, list[str], list[tuple[list[str], float]], int]]:
        """(block, net, feeding pads, [(consumer pads, amps)], how many of these are single blocks) for every rail in the tree and every switch node."""
        jobs = []
        makers: dict[str, list[tuple[dict | None, list[str]]]] = defaultdict(list)
        supplies = self.s.get("supplies", {})
        for name in supplies:
            net = self.netname(name)
            ref = supplies[name] if isinstance(supplies, dict) else None
            if ref and self.pins_on(ref, net):
                makers[net].append((None, self.pins_on(ref, net)))
            else:
                print(f"REVIEW copper from the board input to {short(net)} is not judged; name its connector: \"supplies\": {{\"{short(net)}\": \"J1\"}}")
        for b in self.blocks:
            hit = self.coil(b) if b["type"] == "buck" else None
            ref = hit[0] if hit else b.get("ic") or b.get("part") or b.get("l")
            if b.get("out") and ref:
                makers[self.netname(b["out"])].append((b, self.pins_on(ref, self.netname(b["out"]))))
            if hit:
                jobs.append((b, hit[1], self.pins_on(b["ic"], hit[1]), [(self.pins_on(hit[0], hit[1]), self.output(b))], 1))
        for net, feeds in makers.items():
            alone, wants = [], []
            for b in self.blocks:
                if not b.get("in") or b["type"] in ("clamp", "other") or self.netname(b["in"]) != net or (amps := self.drawn(b)) <= 0:
                    continue
                refs = [b.get("ic") or b.get("part") or b.get("l") or b.get("high")]
                if b["type"] == "load":
                    refs = [r for r in sorted(self.members(b)) if any(n == net and t.startswith("power_in") for n, _, t in self.n.pins[r].values())] or sorted(r for r in self.members(b) if self.pins_on(r, net))
                    if len(refs) > 1:
                        self.assume(f"'{b['name']}' splits its current evenly over {len(refs)} parts (give a hungry part its own load block)")
                if not refs or not all(refs):
                    print(f"REVIEW no pad known for '{b['name']}' on {short(net)}; its copper is not judged")
                    continue
                (alone if len(refs) == 1 else wants).extend((self.pins_on(r, net), amps / len(refs)) for r in refs if self.pins_on(r, net))
            wants = alone + wants
            for maker, src in feeds:  # OR-ed feeds: each one must carry the whole rail
                if src and wants:
                    jobs.append((maker, net, src, wants, len(alone)))
        return jobs

    def copper(self, board_path: str, write: str | None) -> bool:
        from pcb_audit import _load_checked
        board = _load_checked(board_path, all_zone_layers=True)
        if isinstance(board, str):
            raise Uncheckable(board)
        if min(self.oz) <= 0:
            raise Uncheckable("copper_oz: [outer, inner] is needed to judge the board")
        rise = float(self.s.get("trace_rise_c", 10))
        self.assume("parallel tracks and vias share current perfectly (real sharing follows resistance); ground return paths are not judged")
        pours, rules, ok = {z.net for z in board.zones}, [], True
        for b, net, src, wants, alone in self.routes():
            total = sum(a for _, a in wants)
            text = f"{src[0]} feeds {', '.join(p[0] for p, _ in wants[:3])}{' ...' if len(wants) > 3 else ''} on {short(net)}"
            if net in pours:
                try:
                    drop = round(10 * self.v(net)[0], 1)  # 1% of the rail
                except Missing:
                    drop = 20
                single = wants[:alone]
                everyone = [([x for p, _ in wants for x in p], total)] if len(wants) > 1 else []  # the shared trunk
                rules += [{"net": net, "a": src, "b": p, "current_a": round(a, 3), "max_drop_mv": drop} for p, a in single + everyone]
                continue
            scale, tight = copper_capacity(board, net, src, wants, self.oz, rise)
            if scale <= 0:
                ok = False
                self.say("MISSING", b, "copper", f"{text}: no track connects all of these pads", False)
            elif scale < 1e6:
                level = "VIOLATION" if scale < 1 else "REVIEW" if scale < 2 else "OK"
                self.say(level, b, "copper", f"{text}: {total:.2f} A, copper carries {total * scale:.2f} A at {rise:g} C rise; tightest: {tight}", False)
        if rules:
            if write:
                Path(write).write_text(json.dumps({"rules": rules}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
                print(f"NEXT: {len(rules)} path(s) run through pours and are NOT judged here; check them with copper_solver.py {board_path} {write}")
            else:
                ok = False
                print(f"MISSING {len(rules)} path(s) run through pours: add --write-copper FILE and run copper_solver.py on it")
        return ok


def copper_capacity(board: Any, net: str, src: list[str], wants: list[tuple[list[str], float]], oz: tuple[float, float], rise: float) -> tuple[float, str]:
    """Largest factor by which all consumer currents could grow before some set of tracks and vias is full (maximum flow).

    Every track and via is a node whose capacity is its IPC-2221 current; pads are unlimited. Shared trunks, parallel
    tracks, vias in series, and different copper weights per layer all follow from that. Returns (factor, tightest copper).
    """
    from pcb_audit import Segment, _cross, _pt_rot_rect_dist, _pt_seg_dist, _via_layer_set
    pads = [p for fp in board.footprints.values() for p in fp.pads if p.net == net]
    vias = [v for v in board.vias if v.net == net]
    whole = [s for s in board.segments if s.net == net]
    segs = []
    for s in whole:  # cut each track where something joins it, so currents leaving in opposite directions are not added up
        dx, dy = s.x2 - s.x1, s.y2 - s.y1
        size = math.hypot(dx, dy)
        touch = [(p.wx, p.wy) for p in pads if s.layer in p.layers] + [(v.x, v.y) for v in vias if s.layer in _via_layer_set(v, board.copper_layers)]
        for t in whole:
            if t is not s and t.layer == s.layer:
                touch += [(t.x1, t.y1), (t.x2, t.y2)]
                if _cross(s, t):
                    k = ((t.x1 - s.x1) * (t.y2 - t.y1) - (t.y1 - s.y1) * (t.x2 - t.x1)) / (dx * (t.y2 - t.y1) - dy * (t.x2 - t.x1))
                    touch.append((s.x1 + k * dx, s.y1 + k * dy))
        marks = [0.0]
        for x, y in touch if size else []:
            k = ((x - s.x1) * dx + (y - s.y1) * dy) / size ** 2
            if 0 < k < 1 and math.dist((x, y), (s.x1 + k * dx, s.y1 + k * dy)) <= max(s.width, 1.0) / 2:
                marks.append(k)
        marks.sort()
        marks = [k for i, k in enumerate(marks) if i == 0 or (k - marks[i - 1]) * size > 0.05] + [1.0]
        segs += [Segment(s.layer, s.x1 + a * dx, s.y1 + a * dy, s.x1 + b * dx, s.y1 + b * dy, s.width, net) for a, b in zip(marks, marks[1:])]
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

    near = lambda x, y, s: _pt_seg_dist(x, y, s.x1, s.y1, s.x2, s.y2)[0]
    for i, p in enumerate(pads):
        for j, q in enumerate(pads[:i]):
            if p.layers & q.layers and (_pt_rot_rect_dist(p.wx, p.wy, q) <= 0 or _pt_rot_rect_dist(q.wx, q.wy, p) <= 0 or (p.ref, p.num) == (q.ref, q.num)):
                join(i, j)
        for j, v in enumerate(vias):
            if _pt_rot_rect_dist(v.x, v.y, p) <= v.size / 2 and p.layers & set(_via_layer_set(v, board.copper_layers)):
                join(i, np + ns + j)
        for j, s in enumerate(segs):
            if s.layer in p.layers and near(p.wx, p.wy, s) <= math.hypot(p.sx, p.sy) / 2:
                n = max(1, math.ceil(math.hypot(s.x2 - s.x1, s.y2 - s.y1) / 0.1))
                if any(_pt_rot_rect_dist(s.x1 + (s.x2 - s.x1) * m / n, s.y1 + (s.y2 - s.y1) * m / n, p) <= 0.025 for m in range(n + 1)):
                    join(i, np + j)
    for i, s in enumerate(segs):
        for j, t in enumerate(segs[:i]):
            if s.layer == t.layer and (min(near(s.x1, s.y1, t), near(s.x2, s.y2, t)) <= t.width / 2 or min(near(t.x1, t.y1, s), near(t.x2, t.y2, s)) <= s.width / 2 or _cross(s, t)):
                join(np + i, np + j)
        for j, v in enumerate(vias):
            if s.layer in _via_layer_set(v, board.copper_layers) and near(v.x, v.y, s) <= max(v.size, s.width) / 2:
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


def cmd_check(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or not isinstance(spec.get("blocks"), list) or not spec["blocks"] or spec.get("ambient_c") is None:
        raise Uncheckable("blocks.json needs a non-empty 'blocks' list and 'ambient_c'")
    names = [b.get("name") for b in spec["blocks"]]
    if len(set(names)) != len(names) or not all(names):
        raise Uncheckable("every block needs its own name")
    wrong = [b["name"] for b in spec["blocks"] if b.get("type") not in TOPICS]
    if wrong:
        raise Uncheckable(f"unknown block type in {', '.join(wrong)}; use {', '.join(TOPICS)}")
    d = Design(spec, Netlist(args.netlist), Path(args.root) if args.root else spec_path.parent)
    for b in d.blocks:  # a mistyped reference must not look like a clean block
        need = {"buck": ("ic",), "linear": ("ic",), "series": ("part",), "switch": ("part",), "clamp": ("part",), "half_bridge": ("high", "low"), "filter": ("l",)}.get(b["type"], ())
        lack = [k for k in need + (("in",) if b["type"] != "other" else ()) + (("out",) if b["type"] in ("buck", "linear", "series", "filter") else ()) if not b.get(k)]
        if lack:
            raise Uncheckable(f"block '{b['name']}' ({b['type']}): field {', '.join(lack)} is missing")
        for ref in [b[k] for k in ("ic", "part", "l", "high", "low") if b.get(k)]:
            if ref not in d.n.value:
                raise Uncheckable(f"block '{b['name']}': {ref} is not in the netlist")
    open_items = 0
    left_out = d.coverage()
    for b in d.blocks:
        try:
            getattr(d, b["type"])(b)
        except Missing as exc:
            open_items += 1
            d.say("UNCHECKABLE", b, "data", f"missing {exc}", False)
            for topic in TOPICS[b["type"]]:
                d.answered.discard((b["name"], topic))
        except KeyError as exc:
            open_items += 1
            d.say("UNCHECKABLE", b, "data", f"block field {exc} is missing", False)
    d.agrees()
    d.resistors()
    whole_ok = True
    try:
        d.whole()
    except Missing as exc:
        whole_ok = False
        print(f"UNCHECKABLE whole board: missing {exc}")
    copper_ok = True
    if args.board:
        try:
            copper_ok = d.copper(args.board, args.write_copper)
        except Missing as exc:
            copper_ok = False
            print(f"UNCHECKABLE copper paths: missing {exc}")
    stated, missing = d.questions()
    if common := [x for x in d.lines if x[1] == "-"]:
        print("\n[board]")
        for level, _, topic, text in common:
            print(f"  {level} {topic}: {text}")
    for b in d.blocks:
        print(f"\n[{b['type']}] {b['name']}")
        for level, name, topic, text in d.lines:
            if name == b["name"]:
                print(f"  {level} {topic}: {text}")
    print("\nCURRENT TREE (A, continuous / peak): " + ", ".join(f"{short(k)} {v:.2f} / {d.amps.get((k, True), v):.2f}" for (k, pk), v in d.amps.items() if not pk))
    if d.assumed:
        print("\nASSUMED (replace with datasheet values where it matters):")
        for text in d.assumed:
            print(f"  - {text}")
    bad = sum(x[0] == "VIOLATION" for x in d.lines)
    tight = sum(x[0] == "REVIEW" for x in d.lines)
    unread = [x for x in d.assumed if x not in spec.get("accepted_assumptions", [])]
    if args.strict and (tight or stated or unread):
        print(f"STRICT: a person must still close {tight} REVIEW line(s), read {stated} stated file(s), and accept {len(unread)} assumption(s) under 'accepted_assumptions'")
    rc = 1 if bad else 2 if (args.strict and (tight or stated or unread)) or missing or open_items or left_out or d.orphans or d.lost or not copper_ok or not whole_ok else 0
    print(f"\nBLOCKS: {len(d.blocks)} | violations: {bad} | tight: {tight} | blocks without data: {open_items} | open questions: {missing} | stated only: {stated} | parts in no block: {left_out}")
    if args.out:
        Path(args.out).write_text(json.dumps({"verdict": rc, "assumed": list(d.assumed), "currents": {short(k) + (" peak" if pk else ""): round(v, 4) for (k, pk), v in d.amps.items()},
                                              "lines": [dict(zip(("level", "block", "topic", "text"), x)) for x in d.lines]}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return rc


def cmd_draft(args: argparse.Namespace) -> int:
    n = Netlist(args.netlist)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists() and not args.force:
        raise Uncheckable(f"{out} exists; use --force to replace it")
    d = Design({"blocks": [], "ambient_c": 25}, n, Path("."))
    blocks, parts, nets = [], {}, set()
    blank = lambda kind: {**{k: None for k in NEEDS[kind]}, "source": ""}
    taken = set()
    for ref in sorted(n.value):
        if not n.is_a(ref, "U"):
            continue
        vin = d.pin_net(ref, r"P?V?IN\d?|PVIN|VCC") or ""
        hit = d.coil({"type": "buck", "ic": ref})
        vout = d.pin_net(ref, r"V?OUT\d?|VO")
        if hit and vin and not is_ground(hit[2]):
            blocks.append({"name": f"{ref} {n.value[ref]}", "type": "buck", "ic": ref, "in": short(vin), "out": short(hit[2])})
            parts[ref], parts[hit[0]] = {**blank("buck"), "vref": None}, blank("inductor")
            taken |= {ref, hit[0]}
        elif vout and vin and vin != vout and re.search(r"regul|LDO|linear", n.about[ref], re.I):
            blocks.append({"name": f"{ref} {n.value[ref]}", "type": "linear", "ic": ref, "in": short(vin), "out": short(vout)})
            parts[ref] = blank("linear")
            taken.add(ref)
        else:
            continue
        nets |= {blocks[-1]["in"], blocks[-1]["out"]}
    for ref in sorted(n.value):
        if n.is_a(ref, "F") and len(n.pins[ref]) == 2:
            a, b = (x[0] for x in n.pins[ref].values())
            if short(a) in {q["in"] for q in blocks if q["type"] != "series"}:
                a, b = b, a  # the side that feeds a known converter is the output
            blocks.append({"name": f"{ref} fuse", "type": "series", "part": ref, "in": short(a), "out": short(b)})
            parts[ref] = {**blank("series"), "r_mohm": None, "p_max_w": None}
            taken.add(ref)
    for rail in sorted(nets):
        users = sorted({r for r, _, _, t in n.net[d.netname(rail)] if t.startswith("power_in") and r not in taken and n.is_a(r, "U")})
        if users:
            blocks.append({"name": f"loads on {rail}", "type": "load", "in": rail, "parts": users, "current_a": None, "source": ""})
            taken |= set(users)
    spec = {"ambient_c": None, "copper_oz": [1, 0.5], "nets": {x: None for x in sorted(nets)}, "parts": parts, "blocks": blocks, "supplies": {}, "evidence": {k: "" for k in BOARD_TOPICS}}
    out.write_text(json.dumps(spec, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    rest = [r for r in n.value if ACTIVE.match(r) and r not in taken]
    print(f"DRAFT: {len(blocks)} blocks, {len(parts)} parts to look up -> {out}")
    print(f"Not placed ({len(rest)}): {', '.join(sorted(rest)[:20])}{' ...' if len(rest) > 20 else ''}. Add switch, half_bridge, filter, clamp, load, or other blocks for them.")
    print("Check the in/out direction of fuses, list the board inputs under 'supplies', and take every null from the datasheet.")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("draft", help="Write a skeleton blocks.json from the netlist")
    p.add_argument("netlist")
    p.add_argument("--out", required=True)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_draft)
    p = sub.add_parser("check", help="Run every step and print one verdict")
    p.add_argument("spec")
    p.add_argument("netlist")
    p.add_argument("--board", help=".kicad_pcb: judge the copper on every current path found")
    p.add_argument("--write-copper", help="Write copper_solver.py rules for paths that run through pours")
    p.add_argument("--root", help="Folder that evidence paths refer to (default: folder of the spec)")
    p.add_argument("--out", help="JSON report")
    p.add_argument("--strict", action="store_true", help="Release gate: REVIEW, STATED, and unaccepted ASSUMED lines also return 2")
    p.set_defaults(func=cmd_check)
    args = ap.parse_args()
    try:
        return args.func(args)
    except (Uncheckable, Missing, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"UNCHECKABLE: {exc if isinstance(exc, (Uncheckable, Missing, OSError)) else repr(exc)}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
