#!/usr/bin/env python3
"""List-free schematic screening on a KiCad XML netlist (stdlib only, EXPERIMENTAL heuristics).

Usage: netlist_rules.py <netlist.xml> [--rails rails.json] [--bom bom.csv] [--mate other.xml J1:J1001 ...]

Finds: reversed IC supply pins, reversed or missing flyback diodes, gate dividers, missing gate pull-downs,
swapped or badly pulled-up I2C, USB-C CC resistors, swapped USB data, missing bootstrap capacitors, floating enable/reset,
reversed clamps, one-of-N channel differences, and capacitor/TVS/feedback voltages (with --rails).
rails.json: {"VBUS|VBAT": [0, 60], "\\\\+3V3": [0, 3.6]} = regex on the net name without sheet path -> [min, max] volts.
A third number is the highest voltage during a surge, [0, 30, 53.3]: capacitors are judged with it, the stand-off of a TVS with the second.

A clean run is NOT proof: rules depend on pin names and values. Coverage is printed; keep intent_check.py as the gate.
Exit codes: 0 no violation | 1 violation | 2 uncheckable (bad input, or --min-coverage not reached).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

GROUND = re.compile(r"(?!.*(?:FLT|FAULT|SENSE|DET|OK$|LOSS))(?:(?:[ADPS]|(?:ISO|SEC|PRI|HV|LV|MCU|USB|CAN|ANA|DIG|PWR|SIG|CHASSIS|ANALOG|DIGITAL|POWER|BAT|BATT|MOT|MOTOR|BUS|LOGIC|RS\d+|\d+V\d?)_)?GND(?:A|D|PWR|REF|S)?|VSSA?)(?:$|[_\d])", re.I)
SMALL_FET = re.compile(r"SOT-?(?:23|323|363|523|723)|SC-?70", re.I)
SUPPLY_PIN = re.compile(r"V\+|\+VS|VCC\w?|VDD\w*|VIN|VBAT|AVDD|AVCC")
GROUND_PIN = re.compile(r"[ADP]?GND|VSS\w?|V-|-VS")
MINUS = r"(?:^|[_/ ])-\d+(?:\.\d+)?V"  # -12V and AMP_-5V, but not LOAD-1 or CH_-1
LIVE_NAME = re.compile(r"^(?!.*(?:SENS|DET|MON|GOOD|(?<!VDD_)(?<!VCC_)(?<!VDDA_)(?<!VCCA_)(?<!\dV\d_)(?<!\+\dV_)ADC|(?:^|[/_ -])(?:OK|EN|PG|FB|INT|ALERT|[ADPS]?GND[ADPS\d]*|[ADPS]?VSS[ADPS\d]*|RTN|COM|FLT|FAULT|SHDN)(?:$|[/_ -])))"
                       r"(?:\+|-(?!B)|V(?:BUS|MOT|IN|BAT|CC|DD|M|SYS|PP|S)(?![A-Z])|V(?:DD|CC)A|\d+V|.*(?:NEG|VEE|" + MINUS + r"|\d+V\d*$|BAT\+))", re.I)  # a supply, positive or negative, by its name
BOOT_PIN = re.compile(r"V?B(?:OO)?ST\d?|BOOST\d?|V?BST_(?:BK|[A-D1-4])|BOOT_?[A-D0-4]?|CB(?:OOT)?|BS")
SWITCH_NODE = re.compile(r"(?:SW|LX|PH|PHASE|VSW)(?:_?[A-D1-4])?|SH_?[A-D1-4]")
TVS = re.compile(r"(?:SMAJ|SMBJ|SMCJ|SMDJ|P6SMB|P4SMA|SMF)(\d+(?:\.\d+)?)C?A", re.I)


class Uncheckable(Exception):
    pass


def plain_name(fn: str) -> str:
    """V_{DD} is drawn as VDD with a low DD: the same pin as VDD."""
    return re.sub(r"[_^]\{([^{}]*)\}", r"\1", fn)


def plain_names(pins: list[tuple[str, str]]) -> list[str]:
    """Pin names of one part, [(pad, name)], without the '_pad' that KiCad 10 puts behind every one of them (VCP_12 on pad 12) and without subscripts."""
    told = [(pad, fn) for pad, fn in pins if fn]
    numbered = bool(told) and all(fn == pad or fn.endswith(f"_{pad}") for pad, fn in told) and not all(re.fullmatch(r"Pin_\w+", fn) and fn == f"Pin_{pad}" for pad, fn in told)
    return [plain_name(fn.removesuffix(f"_{pad}") if numbered and fn != pad else fn) for pad, fn in pins]


NOT_FITTED = re.compile(r"(DNP|DNI|DNF|DNM|not fitted|do not (fit|populate|mount))($|[(\s_/:-])|(NF|NM|NS|N/?A)($|[(\s])", re.I)  # NA-12W-K is a relay
PACKAGE = re.compile(r"0?(0201|0402|0603|0805|1206|1210|1812|2010|2220|2512|2816|1005|1608|2012|3216)")


def plain_value(value: str) -> str:
    """R_2k_0402 and C_100n_50V_0402 are house names of libraries: the value is what stands behind the letter."""
    if not (m := re.match(r"(R|C|L|RES|CAP|IND)_(?=\d)", value)):
        return value
    words = [w for w in value[m.end():].split("_") if w]
    if words and all(PACKAGE.fullmatch(w) for w in words):
        return value  # a package and no value
    while len(words) > 1 and PACKAGE.fullmatch(words[0]):
        words.append(words.pop(0))  # R_0603_10k
    if m[1][0] == "R" and re.fullmatch(r"0\d+", words[0]):
        words[0] = "R" + words[0]  # R_010 is a shunt of 10 mohm
    return " ".join(words)


def read_xml(path: str) -> ET.Element:
    """Root of a KiCad XML netlist, its pin names as KiCad 9 and older write them."""
    root = ET.parse(path).getroot()
    older = bool(re.search(r"Eeschema\D*[4-9]\.(?!99)", root.findtext("./design/tool") or ""))
    for c in root.iter("comp"):
        if (v := c.find("value")) is not None and v.text:
            if re.match(r"(R|C|L|FB)[A-Z]?_?\d", c.get("ref", "")):
                v.text = plain_value(v.text)
            if NOT_FITTED.match(v.text) and not any((p.get("name") or "").lower() == "dnp" for p in c.findall("property")):
                ET.SubElement(c, "property", name="dnp")
    parts: dict[str, list[ET.Element]] = defaultdict(list)
    for d in root.iter("node"):
        parts[d.get("ref", "")].append(d)
    for nodes in parts.values():
        rows = [(d.get("pin", ""), d.get("pinfunction") or "") for d in nodes]
        for d, name in zip(nodes, [plain_name(fn) for _, fn in rows] if older else plain_names(rows)):
            if name:
                d.set("pinfunction", name)
    return root


def short(net: str) -> str:
    if not net.startswith("/"):
        return net
    if m := re.search(r"/(Net-\(|unconnected-\()", net):
        return net[m.start() + 1:]
    return net.rsplit("/", 1)[-1]


def is_ground(net: str) -> bool:
    return bool(GROUND.match(short(net)))


def _xml_flag(comp: ET.Element, prop_name: str, field_names: tuple[str, ...] = ()) -> bool:
    """True when KiCad XML marks <property name=...> (present/empty or truthy) or legacy <field> truthy."""
    falsy = {"0", "no", "n", "false", "off"}
    truthy = {"1", "yes", "y", "true", "dnp", "nf", "x", "exclude", "not fitted"}
    for pr in comp.findall("property"):
        if (pr.get("name") or "").lower() == prop_name.lower():
            val = pr.get("value")
            if val is None or val.strip() == "":
                return True
            if val.strip().lower() not in falsy:
                return True
    for fld in comp.findall("./fields/field"):
        if (fld.get("name") or "").lower() in field_names:
            if (fld.text or "").strip().lower() in truthy:
                return True
    return False


USUAL = set("R C L D Q U J P K F FB Y H SW TP NT X JP RN PS BT MH CN CON TB".split())  # the checks know these letters
NO_KIND = re.compile(r"mounting.?hole|fiducial|test.?point|spacer|logo|solder.?jumper|net.?tie|potentiometer|thermistor|\bNTC\b|varistor|\bMOV\b|balun|antenna|buzzer|button|(^|[:_ ])SW_|kailh|tact", re.I)
NO_RULE = re.compile(r"encoder|transformer|switch", re.I)  # only when the package is no chip
PLUG = re.compile(r"conn(ector|_|-|\b)|\bJST|header|socket|terminal|molex|\bjack|JACK_|\bRJ.?\d|RJP-|micro.?usb|usb.?micro|USB[_-][ABC]\b|hdmi|DVI|micro.?sd|uSD|sd.?card|AVRISP|(^|[:_ ])[12]X\d\d|HN\dx\d", re.I)
TWO_PAD = ((re.compile(r"^R_|_R$|^RES", re.I), "R"), (re.compile(r"^CP?_|_C$|^CAP", re.I), "C"), (re.compile(r"^L_|_L$|^IND", re.I), "L"), (re.compile(r"^D_|_D$|SOD-?\d|\bDO-?\d|^SM[ABC]\b", re.I), "D"))
CHIP_BODY = re.compile(r"SOIC|SOP|QFN|QFP|BGA|DFN|[VWUX]?SON|LGA|CSP|SOT-?23-[5-8]|SOT-?(363|563)|(^|[:_ -])[DS]IP(?!_?SW)|PLCC|LCC|\bSO-?\d|MODULE", re.I)
TRANSISTOR_BODY = re.compile(r"SOT|TO-?\d|SC-?\d|D2?PAK|[PD]FN|SON|PPAK|POWER", re.I)


def part_kind(ref: str, value: str, footprint: str, about: str, names: list[str]) -> str:
    """The letter a part would have in an ordinary schematic, for boards that call a chip IC2, GL850G1, or N1, and a transistor FET1; '' when no rule is about it."""
    letters = (re.match(r"[A-Za-z_+-]*", ref) or [""])[0].upper().strip("_+-")
    if letters in ("CN", "CON", "CONN", "TB"):
        return "J"
    if re.fullmatch(r"R_?(SENSE|SNS|SHUNT|SH|CS)(_\w*)?", letters):
        return "R"
    body = footprint.split(":")[-1]
    if letters in ("U", "D") and len(names) in (2, 3, 4) and {re.sub(r"_?\d+$", "", n.upper()).replace("ANODE", "A").replace("CATHODE", "K") for n in names} in ({"A", "K"}, {"A", "C"}):
        return "D"  # a rectifier that somebody numbered as a chip
    if letters in USUAL:
        return "J" if letters == "U" and re.search(r"AMASS|(^|_)(XT|MR|MT)(30|60|90)|JST|TerminalBlock" + (r"|Pin(Header|Socket)" if len(names) <= 4 else ""), body, re.I) and not CHIP_BODY.search(body) else letters  # a battery plug that somebody numbered as a chip
    if letters in ("IC", "ASIC"):
        return "U"
    text, pads = f"{body} {value}", len(names)
    fns = {re.sub(r"^(GATE|DRAIN|SOURCE|BASE|COLLECTOR|EMITTER)", lambda m: m[0][0], n.upper())[:1] for n in names if re.fullmatch(r"([GDSBCE]|GATE|DRAIN|SOURCE|BASE|COLLECTOR|EMITTER)_?[1-4AB]?", n, re.I)}
    if letters in ("RT", "TH", "NTC", "RV", "MOV", "FID", "ANT", "AE") or NO_KIND.search(text):
        return ""
    if re.search(r"(^|[^A-Z])LED([^A-Z]|$)", text, re.I):
        return "D" if pads == 2 else ""  # an LED with a data line is no diode
    if re.search(r"fuse|\bPTC\b", text, re.I) or letters == "PTC":
        return "F"
    if letters in ("TVS", "ESD", "Z", "ZD", "DZ"):
        return "U" if pads >= 5 else "D"  # an array with a supply pin of its own is judged like a chip
    if pads == 2 and (two := next((kind for rx, kind in TWO_PAD if rx.search(body)), "")):
        return two
    if pads >= 3 and (fns >= {"G", "D", "S"} or fns >= {"B", "C", "E"} or (letters in ("T", "TR", "FET", "MOS", "VT") and pads == 3 and TRANSISTOR_BODY.search(body))):
        return "Q"
    if pads >= 4 and CHIP_BODY.search(body) or pads >= 3 and re.search(r"regulator|\bLDO\b", about, re.I):
        return "U"  # a chip in a socket is a chip, a USB-C controller is no connector
    if PLUG.search(text) or re.search(r"\bconnector\b|receptacle", about, re.I):
        return "J"
    return "" if NO_RULE.search(text) else "U" if pads >= 5 and CHIP_BODY.search(text) else ""


OHM_WORDS = tuple((re.compile(rf"(?<![A-Za-z]){word}[- ]?ohms?\b", re.I), letter) for word, letter in (("milli", "m"), ("micro", "u"), ("kilo", "k"), ("mega?", "M")))


def ohms(value: str) -> float | None:
    """Parse 4k7, 4.7k, 4,7k, 0R1, R001, 330, 1M, 10 kOhm, 1.5 Milliohm, milliohms (10m, 50mR, 10m5), and microohms (300u). Returns 0.0 for jumpers."""
    for word, letter in OHM_WORDS:
        value = word.sub(f"{letter}ohm", value)
    value = re.sub(r"^\s*R(?=\d+(\.\d+)?\s*[kKM](\d|\W|$))", "", value)  # R10k is 10k, R10 is 0.1 ohm
    v = value.strip().replace(",", ".").replace("\u2126", "").replace("\u03a9", "")
    mult = {"R": 1.0, "r": 1.0, "K": 1e3, "k": 1e3, "M": 1e6, "m": 1e-3, "u": 1e-6, "\u00b5": 1e-6, "\u03bc": 1e-6, "": 1.0}  # M = mega, m = milli
    if m := re.match(r"[Rr](\d+)(?![\d.])", v):
        return float(f"0.{m[1]}")
    if m := re.match(r"(\d+)([RrKkMmu\u00b5\u03bc])(\d+)(?![\d.])", v):
        return float(f"{m[1]}.{m[3]}") * mult[m[2]]
    if m := re.match(r"(\d+(?:\.\d+)?)\s*([RrKkMmu\u00b5\u03bc]?|U(?=\s*ohm))", v, re.I if re.search(r"\dU\s*ohm", v, re.I) else 0):
        return float(m[1]) * mult.get(m[2], 1e-6)
    if m := re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*([kKMmu\u00b5\u03bc]?)\s*ohms?\b", v, re.I):  # behind a part number: 'RLP25 5mohm'
        return float(m[1]) * mult.get(m[2], 1e-6)
    return None


def array_parts(pins: dict[str, str]) -> dict[str, str]:
    """{pad: 'R1'} when every pad of a part is one end of a resistor in a pack (pin names R1.1, R1.2, R2.1 ...), else {}."""
    got = {pad: m[1] for pad, fn in pins.items() if (m := re.fullmatch(r"(R\d+)\.[12]", fn))}
    return got if len(got) == len(pins) >= 4 and set(Counter(got.values()).values()) == {2} else {}


class Netlist:
    def __init__(self, path: str) -> None:
        root = read_xml(path)
        self.sheet_prefixes = sorted(
            {s.get("name") or "" for s in root.iter("sheet") if (s.get("name") or "").startswith("/") and (s.get("name") or "") != "/"},
            key=len,
            reverse=True,
        )
        self.all_value: dict[str, str] = {}
        self.value: dict[str, str] = {}
        self.footprint: dict[str, str] = {}
        self.about: dict[str, str] = {}
        self.dnp: set[str] = set()
        self.exclude_from_board: set[str] = set()
        for c in root.iter("comp"):
            ref = c.get("ref", "")
            val = c.findtext("value") or ""
            self.all_value[ref] = val
            self.footprint[ref] = c.findtext("footprint") or ""
            lib = c.find("libsource")
            self.about[ref] = f"{lib.get('part', '')} {lib.get('description', '')}" if lib is not None else ""
            if _xml_flag(c, "dnp", ("dnp", "do not populate", "not fitted")):
                self.dnp.add(ref)
            else:
                self.value[ref] = val
            if _xml_flag(c, "exclude_from_board", ("exclude_from_board",)):
                self.exclude_from_board.add(ref)
        self.raw_net: dict[str, list[tuple[str, str, str, str]]] = {}
        self.net: dict[str, list[tuple[str, str, str, str]]] = {}
        self.pins: dict[str, dict[str, tuple[str, str, str]]] = defaultdict(dict)
        for n in root.iter("net"):
            name = n.get("name") or ""
            if not name or name in self.raw_net:
                raise Uncheckable(f"unnamed or duplicate net in netlist: {name!r}")
            raw_nodes = []
            fitted_nodes = []
            for d in n.iter("node"):
                ref, pin, fn, typ = d.get("ref", ""), d.get("pin", ""), d.get("pinfunction") or "", d.get("pintype") or ""
                raw_nodes.append((ref, pin, fn, typ))
                if ref not in self.dnp:
                    fitted_nodes.append((ref, pin, fn, typ))
                    self.pins[ref][pin] = (name, fn, typ)
            self.raw_net[name] = raw_nodes
            self.net[name] = fitted_nodes
        for ref in list(self.pins):  # each resistor of a pack is a resistor of its own: R2@RN1
            if own := array_parts({pad: fn for pad, (_, fn, _) in self.pins[ref].items()}):
                for pad, name in own.items():
                    new = f"{name}@{ref}"
                    self.value[new], self.footprint[new], self.about[new] = self.value[ref], self.footprint[ref], self.about[ref]
                    self.pins[new][pad] = self.pins[ref][pad]
                self.net = {n: [(f"{own[p]}@{ref}", p, fn, t) if r == ref else (r, p, fn, t) for r, p, fn, t in rows] for n, rows in self.net.items()}
                del self.pins[ref], self.value[ref]
        self.kind = {r: part_kind(r, v, self.footprint[r], self.about[r], [f for _, f, _ in self.pins[r].values()]) for r, v in self.value.items() if "@" not in r and r in self.pins}
        # The far side of an isolated converter has a ground of its own name. Proof is needed: nothing but ground pins, capacitors, and plugs there,
        # no supply, no signal, and no second ground pin of the same chip on the real ground. A ground pin on a wrong line must stay a fault.
        ground_pin = lambda fn: bool(re.fullmatch(r"[ADPS]?GND\w?|VSS\w?|EP(AD)?|RTN|V?(IN|OUT)-|THERMAL\w*", fn, re.I))

        def far(name: str, rows: list[tuple[str, str, str, str]]) -> bool:
            if LIVE_NAME.search(short(name)):
                return False
            chips = [(r, fn) for r, _, fn, t in rows if self.is_a(r, "U")]
            if not any(re.fullmatch(r"[ADPS]?GND\w?|VSS\w?", fn, re.I) for _, fn in chips) or not all(ground_pin(fn) for _, fn in chips):
                return False
            if any(t.startswith("power_out") and not fn.endswith("-") for _, _, fn, t in rows):
                return False
            if any(self.is_a(r, "L") or self.is_a(r, "Q") and re.fullmatch(r"[DGCB]\d?|DRAIN|GATE|COLLECTOR|BASE", fn, re.I) for r, _, fn, _ in rows):
                return False  # a coil or the switched end of a transistor: a switch node, no ground
            return not any(f == fn and n != name and GROUND.match(self.sheet_short(n)) for r, fn in chips for n, f, _ in self.pins[r].values())

        self.far_ground = {n for n, rows in self.net.items() if far(n, rows)}
        # Many makers deliver symbols whose pins are all "passive": there the names of the pins must tell which net is a supply.
        self.fed_by_name = {n for r in self.pins if self.is_a(r, "U") and not any(t.startswith("power") for *_, t in self.pins[r].values())
                            for n, fn, _ in self.pins[r].values() if re.fullmatch(r"[ADP]?VCC\w?|[ADP]?VDD\w*|VCCIO|VIN_\d\w*|VBAT" + (r"|VIN|VOUT" if {"VIN", "VOUT"} <= {f for _, f, _ in self.pins[r].values()} and len(self.pins[r]) <= 8 or re.search(r"regulator|\bLDO\b|DC-?DC|converter|\bbuck|\bboost", self.about[r], re.I) and not re.search(r"\bADC\b|\bDAC\b|analog[- ]to[- ]|[- ]to[- ]analog", self.about[r], re.I) else ""), fn) and not n.startswith("unconnected") and not any(t.startswith("power") for *_, t in self.net[n])}
        if not self.raw_net or not self.all_value:
            raise Uncheckable(f"no components/pins in {path} (is this a KiCad XML netlist?)")

    def sheet_short(self, net: str) -> str:
        if net.startswith("/"):
            for pref in self.sheet_prefixes:
                if net.startswith(pref):
                    return net[len(pref):]
        return short(net)

    def is_gnd(self, net: str) -> bool:
        return net in self.far_ground or bool(GROUND.match(self.sheet_short(net)))

    def true_gnd(self, net: str) -> bool:
        """Ground by its name alone, for rules in which a mistake about the far side would call a right transistor wrong."""
        return bool(GROUND.match(self.sheet_short(net)))

    def is_a(self, ref: str, prefix: str) -> bool:
        return bool(re.match(prefix + r"\d", ref) or ((k := self.kind.get(ref)) and re.fullmatch(prefix, k)))

    def letter(self, ref: str) -> str:
        return (self.kind.get(ref) or ref)[0]

    def by_function(self, ref: str, name: str) -> str | None:
        return next((n for n, fn, _ in self.pins[ref].values() if fn == name), None)

    def others(self, ref: str, net: str) -> list[str]:
        return [n for n, _, _ in self.pins[ref].values() if n != net]

    def is_supply(self, net: str) -> bool:
        return not self.is_gnd(net) and (net in self.fed_by_name or any(t.startswith("power") for *_, t in self.net.get(net, ())))


def check_supply_pins(d: Netlist):
    for ref in d.value:
        if not d.is_a(ref, "U"):
            continue
        for pin, (net, fn, _) in d.pins[ref].items():
            if fn in ("V-", "-VS"):
                name = d.sheet_short(net)
                minus = re.search(r"^-|NEG|VEE|" + MINUS, name, re.I) and not any(f in ("V+", "+VS") and n == net for n, f, _ in d.pins[ref].values())
                fed = any(SUPPLY_PIN.fullmatch(f) or t.startswith("power_out") for _, _, f, t in d.net[net])  # its own V+ counts too
                if minus or not (fed or LIVE_NAME.search(name)):
                    continue  # the negative supply of an amplifier
            if GROUND_PIN.fullmatch(fn) and re.match(r"EARTH", d.sheet_short(net), re.I):
                continue  # drawn with the earth symbol: a ground, but never counted as the return of a capacitor
            if SUPPLY_PIN.fullmatch(fn) and re.match(r"EARTH", d.sheet_short(net), re.I):
                yield "VIOLATION", "supply-pin", ref, f"pin {pin} ({fn}) is on net {d.sheet_short(net)}"
                continue
            if GROUND_PIN.fullmatch(fn) and re.search(r"(COM|RTN|NEG|DCN|_N|-|0V|GND\w*|VSS\w*)$", short(net), re.I) and any((SUPPLY_PIN.fullmatch(f) or t.startswith("power") and not GROUND_PIN.fullmatch(f)) and n != net and not d.is_gnd(n) and any(d.is_a(r, "C") and n in d.others(r, net) for r, *_ in d.net[net]) for n, f, t in d.pins[ref].values()):
                continue  # its own supply is buffered against this net: a part that rides on another potential
            if (SUPPLY_PIN.fullmatch(fn) and d.is_gnd(net)) or (GROUND_PIN.fullmatch(fn) and d.is_supply(net)):
                yield "VIOLATION", "supply-pin", ref, f"pin {pin} ({fn}) is on net {d.sheet_short(net)}"


def check_single_pins(d: Netlist):
    """A drawn net that reaches only one pin: the part it was meant for is missing or the wire ends early."""
    for net, nodes in d.raw_net.items():
        if len({(r, p) for r, p, *_ in nodes}) == 1 and not net.lower().startswith("unconnected") and not nodes[0][3].endswith("no_connect"):
            ref, pin, fn, typ = nodes[0]
            if ref in d.dnp:
                continue
            if d.is_a(ref, "U") and not re.match(r"Net-\(.*-Pad\w+\)$", short(net)) and (fn or not short(net).startswith("Net-(")):  # KiCad 5 gives every open pin a net
                bare = lambda t: re.sub(r"[^A-Z0-9]", "", t.upper())
                twins = [n for n in d.net if n != net and short(n) == short(net) and len(d.net[n]) > 1 and not any(d.value.get(r) == d.value[ref] for r, *_ in d.net[n])]  # the same chip there means a repeated sheet
                own = not twins and PORT_PIN.match(fn) and len(bare(short(net))) > 1 and bare(short(net)) in {bare(x) for x in (fn, *re.split(r"[/ ]", fn))}  # a label that only repeats the name of a port pin; on RON or FB it is a missing resistor
                yield ("VIOLATION" if twins or typ.startswith(("input", "passive", "power_in")) and not own else "REVIEW"), "single-pin", ref, f"pin {pin} ({fn}) is the only pin on net {d.sheet_short(net)}: " + (
                    f"{twins[0]} has the same name on another sheet, and a local label does not reach there" if twins else "a part is missing, or mark the pin as unconnected")


def check_fets(d: Netlist):
    connectors = {r for r in d.value if d.is_a(r, "J") or d.is_a(r, "P")}
    for ref in d.value:
        if not d.is_a(ref, "Q"):
            continue
        g, s, dr = d.by_function(ref, "G"), d.by_function(ref, "S"), d.by_function(ref, "D")
        if not (g and s and dr) or d.is_supply(g) or len(d.net[g]) > 9:
            continue  # gate tied to a rail = level shifter / cascode, not a switch
        sense = any(d.is_a(r, "R") and (v := ohms(d.value[r])) is not None and v < 0.5 and any(d.is_gnd(x) for x in d.others(r, s)) for r, *_ in d.net[s])
        low_side = d.is_gnd(s) or sense
        if not low_side or SMALL_FET.search(d.footprint[ref]):
            continue
        ret = lambda n: n == s or d.is_gnd(n)
        direct = [(ohms(d.value[r]), r) for r, *_ in d.net[g] if d.is_a(r, "R") and any(ret(x) for x in d.others(r, g))]
        series = [(ohms(d.value[r]), r, x) for r, *_ in d.net[g] if d.is_a(r, "R") for x in d.others(r, g) if not ret(x)]
        upstream = [r2 for _, _, x in series for r2, *_ in d.net[x] if d.is_a(r2, "R") and any(ret(y) for y in d.others(r2, x))]
        if not direct and not upstream:
            driven = any(d.is_a(r, "U") for n in [g] + [x for *_, x in series] for r, *_ in d.net[n])
            yield "REVIEW", "gate-pulldown", ref, "no gate-to-source resistor" + (" (confirm the driver holds the gate low when unpowered)" if driven else "")
        for rs, a, _ in series:
            for rp, b in direct:
                if rs and rp and rp / (rs + rp) < 0.7:
                    yield "VIOLATION", "gate-divider", ref, f"{a} and {b} divide the gate drive to {100 * rp / (rs + rp):.0f}%"
        diodes = [(r, d.by_function(r, "K"), d.by_function(r, "A")) for r, *_ in d.net[dr] if d.is_a(r, "D")]
        for r, k, a in diodes:
            if k == dr and a and d.is_supply(a) or (k == dr and a and any(c in connectors for c, *_ in d.net[a]) and not d.is_gnd(a)):
                yield "VIOLATION", "flyback-reversed", r, f"cathode on switched node {d.sheet_short(dr)}, anode on {d.sheet_short(a)}: shorts the supply when {ref} turns on"
        half_bridge = any(d.is_a(r, "Q") and r != ref and fn == "S" for r, _, fn, _ in d.net[dr])
        if any(r in connectors for r, *_ in d.net[dr]) and not diodes and not half_bridge:
            yield "REVIEW", "flyback-missing", ref, f"{d.sheet_short(dr)} leaves the board without a flyback diode or clamp (required for inductive loads)"


P_TYPE = re.compile(r"\bP[- _]?CH(ANNEL)?\b|PMOS|\bP-?MOSFET|MOSFET[_ ]P\b|^(AO34(01|07|13|15|19)|IRLML(64|52|63|93|22)|SI23(01|05|07|33|65)|BSS84|BSS83P|DMP|FDN3(40|58|60)P|AO44(07|35)|NDS03)", re.I)
N_TYPE = re.compile(r"\bN[- _]?CH(ANNEL)?\b|NMOS|\bN-?MOSFET|MOSFET[_ ]N\b|^(2N700|BSS1(23|38)|AO34(00|02|04)|IRLZ|IRLML(25|62|00|20|24)|SI23(00|02|18)|DMN|CSD1|FDN337)", re.I)


def fet_type(d: Netlist, ref: str) -> str:
    text = f"{d.value[ref]} {d.about[ref]}"
    p, n = bool(P_TYPE.search(text)), bool(N_TYPE.search(text))
    return "" if p and n else "P" if p else "N" if n else ""  # a complementary pair is both


def check_fet_sides(d: Netlist):
    """Source and drain the right way round, and a resistor that settles the gate while nothing drives it."""
    bare = []
    for ref in d.value:
        g, s, dr = (d.by_function(ref, x) for x in "GSD")
        if not d.is_a(ref, "Q") or not (g and s and dr) or s == dr or len(d.pins[ref]) > 9:
            continue
        kind = fet_type(d, ref)
        minus = any(re.search(r"^-|NEG|VEE|" + MINUS, d.sheet_short(x), re.I) for x in (s, dr))  # below ground the sides change
        series = any(d.is_a(r, "Q") and r != ref and f.upper().startswith(("S", "D")) and {d.by_function(r, "S"), d.by_function(r, "D")} != {s, dr} for r, _, f, _ in d.net[s])  # two in a row: the other one blocks
        if minus:
            pass
        elif d.true_gnd(dr) and not d.is_gnd(s) and kind != "P":
            yield ("VIOLATION" if kind and not series else "REVIEW"), "fet-reversed", ref, f"drain on ground, source on {d.sheet_short(s)}: " + ("the body diode of an N channel conducts all the time" if kind else "right for a P channel follower, wrong for an N channel")
        elif d.true_gnd(s) and not d.is_gnd(dr) and kind == "P":
            yield "VIOLATION", "fet-reversed", ref, f"a P channel with its source on ground cannot switch {d.sheet_short(dr)}"
        if kind != "P" and d.is_supply(g):  # a level shifter: its source looks at the side that has the gate's own voltage
            pulled = lambda net: {x for r, *_ in d.net[net] if d.is_a(r, "R") for x in d.others(r, net) if d.is_supply(x)}
            if g in pulled(dr) and pulled(s) and g not in pulled(s):
                yield "VIOLATION", "fet-reversed", ref, f"level shifter with its gate on {d.sheet_short(g)}: the source must be on the line that is pulled up to {d.sheet_short(g)}, and that is the drain ({d.sheet_short(dr)})"
        series = series or any(d.is_a(r, "Q") and r != ref and f.upper().startswith("D") and d.by_function(r, "G") == g and d.by_function(r, "S") != s for r, _, f, _ in d.net[dr])  # or drain to drain with one gate signal
        near = [g] + [x for r, *_ in d.net[g] if d.is_a(r, "R") and (v := ohms(d.value[r])) is not None and v < 1000 and len(d.pins[r]) == 2 for x in d.others(r, g) if x not in (s, dr) and not d.is_gnd(x) and not d.is_supply(x)]
        ties = {(x, d.letter(r)) for n in near for r, *_ in d.net[n] if d.is_a(r, "(R|D)") and len(d.pins[r]) == 2 for x in d.others(r, n) if x in (s, dr)}
        tied = {x: {letter for y, letter in ties if y == x} for x, _ in ties}
        if dr in tied and s not in tied and not d.is_gnd(s) and not d.is_gnd(dr) and (kind == "P" or kind == "N" and "D" in tied[dr]):
            if kind == "P" and "D" in tied[dr] and d.is_supply(g) and not series:  # charger with a power path: the gate is the charging supply, and its diode feeds the load
                yield "VIOLATION", "fet-reversed", ref, f"{d.sheet_short(g)} drives the gate and feeds {d.sheet_short(dr)} through a diode, and that side is the drain: the body diode passes it on to {d.sheet_short(s)} without control. The load belongs at the source, the battery at the drain"
                continue
            yield ("VIOLATION" if kind == "P" and not series else "REVIEW"), "fet-reversed", ref, f"the {'resistor that turns it off' if 'R' in tied[dr] else 'clamp of its gate'} goes to the drain ({d.sheet_short(dr)}) and nothing goes to the source ({d.sheet_short(s)}): source and drain look swapped" + (", unless it is one of two back to back, where the supply side is a usual place for it" if series else "")
        line, held = [g], False
        for n in line:  # through series resistors up to whatever drives the gate
            for r, *_ in d.net[n]:
                if d.is_a(r, "R") and (v := ohms(d.value[r])) is not None:
                    for x in d.others(r, n):
                        if x == s or d.is_gnd(x) or d.is_supply(x):
                            held = True
                        elif v <= 100e3 and x not in line and len(line) < 6:
                            line.append(x)
                        elif v > 100e3 and x not in line and any(d.is_a(c, "C") for c, *_ in d.net[x]) and any(d.is_a(q, "D") and f == "K" for q, _, f, _ in d.net[x]):
                            held = True  # 1M to the store of a charge pump
        rows = [(r, f, t) for n in line for r, _, f, t in d.net[n] if r != ref and not d.is_a(r, "(R|C|TP|D)") and not (d.is_a(r, "Q") and f.startswith("G"))]
        if held or d.is_gnd(g):
            continue
        if kind == "P" and any(d.is_a(r, "J") for r, *_ in d.net[g]):
            yield "REVIEW", "gate-open", ref, f"its gate is the net {d.sheet_short(g)} of a connector and no resistor settles it: with the plug out the gate floats"
            continue
        if d.is_supply(g):
            continue
        if not rows:
            clamps = {r for n in line for r, *_ in d.net[n] if d.is_a(r, "D")}
            if all(x in (s, *line) or d.is_gnd(x) for r in clamps for n, _, _ in d.pins[r].values() for x in [n]):  # a clamp from gate to source drives nothing
                yield "VIOLATION", "gate-open", ref, f"nothing drives the gate ({d.sheet_short(g)})"
        elif len({r for r, *_ in rows}) == 1 and d.is_a(rows[0][0], "Q") and rows[0][1] in ("D", "C", "D1", "D2", "C1", "C2"):
            yield "VIOLATION", "gate-open", ref, f"{rows[0][0]} can move the gate one way only, and no resistor brings it back"
        elif all(d.is_a(r, "J") or d.is_a(r, "U") and t.startswith(("bidirectional", "passive", "tri_state", "unspecified")) and not re.search(r"GATE|DRV|OUT|^[HL]O\d?$|^[GD][HL]_?\w?$|^[HL]G\d?$", f, re.I) for r, f, t in rows):
            bare.append(f"{ref} ({rows[0][0]})")
    if bare:
        yield "REVIEW", "gate-open", bare[0].split()[0], f"{len(bare)} gate(s) hang on a controller pin or a connector without a resistor: {', '.join(bare[:10])}. While that pin is an input (reset, programming) or the plug is out, the transistor may be half on"


def check_fet_pairs(d: Netlist):
    """Two equal transistors in a row with one gate signal are there to block both ways: source to source or drain to drain."""
    side = {r: {d.by_function(r, "S"): "source", d.by_function(r, "D"): "drain"} for r in d.value if d.is_a(r, "Q") and d.by_function(r, "S") and d.by_function(r, "D")}

    def gates(r: str) -> set[str]:
        """The gate net and the one behind its series resistor, without rails: two level shifters with their gates on 3.3 V are no pair."""
        g = d.by_function(r, "G")
        near = {g} | {x for q, *_ in d.net[g] if d.is_a(q, "R") and (v := ohms(d.value[q])) is not None and v <= 100 for x in d.others(q, g)} if g else set()
        return {n for n in near if not d.is_gnd(n) and not d.is_supply(n)}

    for a in sorted(side):
        for b in sorted(side):
            if a < b and gates(a) & gates(b) and (fet_type(d, a) == fet_type(d, b) if fet_type(d, a) else d.value[a] == d.value[b]):
                mid = set(side[a]) & set(side[b])
                if len(mid) == 1 and len(side[a]) == len(side[b]) == 2 and not d.is_gnd(next(iter(mid))) and side[a][next(iter(mid))] != side[b][next(iter(mid))]:
                    yield "VIOLATION", "pair-one-way", a, f"{a} and {b} share their gate and meet {side[a][next(iter(mid))]} to {side[b][next(iter(mid))]} on {d.sheet_short(next(iter(mid)))}: both body diodes point the same way, so the pair never blocks that direction"


TAB_PACKAGE = re.compile(r"SOT-?223|SOT-?89|TO-?(252|263|220|247|264|268|3P)|D2?PAK", re.I)


def check_transistor_pins(d: Netlist):
    """Symbol pin order against the package: the tab is the back of the die, so it is the drain or the collector."""
    for ref in sorted(d.value):
        if not d.is_a(ref, "Q"):
            continue
        word = {"GATE": "G", "DRAIN": "D", "SOURCE": "S", "BASE": "B", "COLLECTOR": "C", "EMITTER": "E"}
        fn = {p: re.sub(r"\d+$", "", f).upper() for p, (_, f, _) in d.pins[ref].items()}
        fn = {p: word.get(f, f) for p, f in fn.items()}
        kind = {"G", "D", "S"} if {"G", "D", "S"} <= set(fn.values()) else {"B", "C", "E"} if {"B", "C", "E"} <= set(fn.values()) else None
        if kind is None:
            continue
        back = "D" if "D" in kind else "C"
        fp = d.footprint[ref]
        tab = (re.search(r"TabPin(\d+)", fp) or ["", "2"])[1]
        if re.search(r"TO-?2(47|64)-4", fp, re.I) and "TabPin" not in fp:
            tab = "1"  # D, S, Kelvin source, G
        if TAB_PACKAGE.search(fp) and not re.search(r"-[5-9](_|$)", fp) and fn.get(tab) in kind - {back}:
            yield "VIOLATION", "package-pinout", ref, f"pad {tab} is the tab of {fp.split(':')[-1]} and the symbol calls it {fn[tab]}; the tab of a transistor is its {'drain' if back == 'D' else 'collector'}, so the symbol has the wrong pin order"
        elif TAB_PACKAGE.search(fp) and len(fn) == 3 and fn.get("1") in ("S", "E") and fn.get(tab) == back:
            yield "REVIEW", "package-pinout", ref, f"pad 1 of {fp.split(':')[-1]} is the {'source' if back == 'D' else 'emitter'} in the symbol; nearly all such parts have the {'gate' if back == 'D' else 'base'} there, compare with the datasheet"
        elif re.search(r"SOT-?23(-3)?(_|$)", fp) and fn.get("3") in kind - {back}:
            yield "REVIEW", "package-pinout", ref, f"pad 3 of a three-pin SOT-23 is nearly always the {'drain' if back == 'D' else 'collector'}, the symbol calls it {fn['3']}; compare with the datasheet"
        elif re.search(r"SOT-?23(-3)?(_|$)", fp) and len(fn) == 3 and fn.get("1") in ("S", "E"):
            yield "REVIEW", "package-pinout", ref, f"pad 1 of SOT-23 is the {'source' if back == 'D' else 'emitter'} in the symbol; nearly all such parts have the {'gate' if back == 'D' else 'base'} there, compare with the datasheet"


HOLD_PIN = re.compile(r"[~/]?\{?/?(DE|N?RE|RE[_/]?N|RE#|OE\d?|N?OE|TXEN|EN\d?|ENABLE|STBY?|SLEEP|N?SLP|INH|SHDN|SHUTDOWN)\}?N?", re.I)


def check_reset_levels(d: Netlist, settled: set[str] = frozenset()):
    """Control pins that only a controller pin holds: while it is in reset or being programmed, nothing defines their level."""
    def onward(ref: str, net: str) -> str | None:
        ends = {n for n, _, _ in d.pins[ref].values()}
        return next(iter(ends - {net})) if len(ends) == 2 else None

    for net, rows in d.net.items():
        held = [(r, f) for r, _, f, t in rows if d.is_a(r, "U") and HOLD_PIN.fullmatch(f) and not t.startswith(("output", "power"))]
        if not held or d.is_gnd(net) or d.is_supply(net) or net in settled:
            continue
        ref, seen, todo, drive, fixed = held[0][0], {net}, [net], [], False
        while todo:  # through series resistors to whatever drives or pulls
            here = todo.pop()
            for r, p, f, t in d.net[here]:
                if (r, f) in held or d.is_a(r, "C") or d.is_a(r, "TP") or d.is_a(r, "D"):
                    continue  # none of these sets a level
                if d.is_a(r, "R") and (far := onward(r, here)) is not None:
                    if d.is_gnd(far) or d.is_supply(far):
                        fixed = True
                    elif far not in seen and len(seen) < 4:
                        seen.add(far)
                        todo.append(far)
                elif d.is_a(r, "U") and r != ref and t in ("bidirectional", "tri_state", "passive", "unspecified"):
                    drive.append(r)
                else:
                    fixed = True  # an output, a connector, a switch, a transistor: not for this rule to judge
        if fixed or len(set(drive)) != 1 or seen & settled:
            continue
        names = {re.sub(r"[~{}/#_]", "", f).upper() for _, f in held}
        if "DE" in names and names & {"RE", "NRE", "REN"}:
            yield "VIOLATION", "reset-level", ref, f"{short(net)}: DE and RE are joined and only {drive[0]} drives them. Inside the chip DE is usually pulled down and RE up, so during reset the level lies in between and the driver may hold the bus: add 1k to 10k to ground"
        else:
            yield "REVIEW", "reset-level", ref, f"{short(net)}: only {drive[0]} drives {', '.join(sorted(names))}; during its reset the level comes from a pull inside {ref}, if the datasheet names one"


SWITCH_PIN = re.compile(r"IN_?\d?[AB]?|[HL]IN_?\d?|IN[HL]_?[A-C\d]?|PWM_?\d?|N(EN|SHDN|STBY|OFF)|(EN|SHDN|STBY|SLEEP|OFF)_?[NB]|ON|ON_?OFF|CTRL", re.I)
PORT_PIN = re.compile(r"P[A-K]\d{1,2}|(GP)?IO_?\d{1,2}|GP\d{1,2}|P\d[._]\d{1,2}", re.I)


def switching_pins(d: Netlist, settled: set[str] = frozenset()) -> dict[str, list[tuple[str, str, list[str]]]]:
    """{controller: [(port pin, net, [parts it switches])]}, through one series resistor."""
    out: dict[str, list[tuple[str, str, list[str]]]] = {}
    for ref in sorted(d.value):
        ports = {p: (n, re.split(r"[/ ]", f)[0]) for p, (n, f, _) in d.pins[ref].items() if PORT_PIN.fullmatch(re.split(r"[/ ]", f)[0])}
        if not d.is_a(ref, "U") or len(ports) < 3:
            continue
        for net, name in sorted(ports.values(), key=lambda x: x[1]):
            if d.is_gnd(net) or d.is_supply(net):
                continue
            reach = {net} | {x for r, *_ in d.net[net] if d.is_a(r, "R") for x in d.others(r, net) if not d.is_gnd(x) and not d.is_supply(x)}
            to = sorted({r for n in reach for r, _, f, t in d.net[n] if r != ref and ((d.is_a(r, "Q") and re.fullmatch(r"(G|GATE|B|BASE)_?\d?", f, re.I))
                         or (d.is_a(r, "U") and not t.startswith(("output", "power")) and any(HOLD_PIN.fullmatch(x) or SWITCH_PIN.fullmatch(x) for x in (f, *re.split(r"[/ ]", f)))))})
            if to and not reach & settled:
                out.setdefault(ref, []).append((name, net, to))
    return out


def check_boot_pins(d: Netlist, settled: set[str] = frozenset()):
    """Pins of a controller that switch something on. Its boot ROM may drive some of them, and only the datasheet tells which."""
    for ref, rows in switching_pins(d, settled).items():
        found = [f"{name} ({d.sheet_short(net)} to {', '.join(to)})" for name, net, to in rows]
        yield "REVIEW", "boot-pins", ref, f"{len(found)} pin(s) switch something: {', '.join(found[:12])}" + (f" and {len(found) - 12} more" if len(found) > 12 else "") + ". Look up in its boot chapter and reset table that none of them is driven or pulled to the ON level before your firmware runs"


def check_packs(d: Netlist):
    """Resistor packs whose pins do not tell which two belong together."""
    for ref in sorted(d.value):
        if re.match(r"(RN|RA|RP)\d", ref) and "@" not in ref and len(d.pins[ref]) >= 4:
            yield "REVIEW", "pack-not-read", ref, "the pin names do not say which pads form a resistor (R1.1, R1.2, ...), so its pull-ups and dividers are not seen by any check"


def _i2c_role(text: str) -> str | None:
    t = re.sub(r"[^A-Z0-9]", " ", text.upper())
    if re.search(r"\b(SCL|I2C CLK|SMBCLK)\d?\b", t):
        return "SCL"
    return "SDA" if re.search(r"\b(SDA|I2C DAT|SMBDAT)\d?\b", t) else None


def check_i2c(d: Netlist, mates: list[tuple[Netlist, dict[str, str]]]):
    nets: set[str] = set()
    for ref in d.value:
        for pin, (net, fn, _) in d.pins[ref].items():
            if not re.search(r"SCL(?!K)|SDA(?!TA)", fn) or net.startswith("unconnected") or d.is_gnd(net) or d.is_supply(net) or re.search(r"SPI|SCK|MOSI|MISO|MDC|MDIO", short(net), re.I) or ("/" in fn and not _i2c_role(short(net))):
                continue
            if len(d.net[net]) < 2:
                continue  # an unused line; check_single_pins names it
            want, have = ("SCL" if "SCL" in fn else "SDA"), _i2c_role(short(net))
            nets.add(net)
            if have and want != have and not ("SCL" in fn and "SDA" in fn):
                yield "VIOLATION", "i2c-swapped", ref, f"pin {pin} ({fn}) is on net {short(net)}"
    nets |= {n for n in d.net if _i2c_role(short(n)) and len(d.net[n]) > 1 and not n.startswith("unconnected")}

    rail = lambda nl, x: nl.is_supply(x) or short(x).startswith("+")

    def bus(nl: Netlist, net: str) -> set[str]:
        """The line with everything behind its series resistors: a 0 ohm link or 100 ohm does not end a bus."""
        seen, todo = {net}, [net]
        while todo:
            n = todo.pop()
            for r, *_ in nl.net[n]:
                if nl.is_a(r, "R") and (v := ohms(nl.value[r])) is not None and v <= 330:
                    for x in nl.others(r, n):
                        if x not in seen and not rail(nl, x) and not nl.is_gnd(x):
                            seen.add(x)
                            todo.append(x)
        return seen

    def pulls(nl: Netlist, net: str) -> list[float]:
        return [v for n in bus(nl, net) for r, *_ in nl.net[n] if nl.is_a(r, "R") for x in nl.others(r, n) if rail(nl, x) and (v := ohms(nl.value[r])) is not None]

    mate_refs = {j for _, m in mates for j in m}
    told: set[str] = set()
    for net in sorted(nets):
        line = bus(d, net)
        if line & told:
            continue
        told |= line
        vals = pulls(d, net)
        for other, mapping in mates:
            for ref, pin in [(r, p) for n in sorted(line) for r, p, *_ in d.net[n]]:
                if ref in mapping and pin in other.pins[mapping[ref]]:
                    vals += pulls(other, other.pins[mapping[ref]][pin][0])
        if not vals:
            offboard = [r for n in sorted(line) for r, *_ in d.net[n] if (d.is_a(r, "J") or d.is_a(r, "P")) and r not in mate_refs]
            odd = [(r, x) for n in sorted(line) for r, *_ in d.net[n] if d.is_a(r, "R") and 700 <= (ohms(d.value[r]) or 0) <= 12000 for x in d.others(r, n) if not d.is_gnd(x) and x not in line and any("output" in t for *_, t in d.net[x])]
            if odd:
                yield "REVIEW", "i2c-pullup", short(net), f"{odd[0][0]} pulls it to {short(odd[0][1])}, which an output drives: the bus works only while that line is high"
            elif offboard:
                yield "REVIEW", "i2c-pullup", short(net), f"no pull-up here; check the board behind {offboard[0]} (use --mate)"
            else:
                yield "VIOLATION", "i2c-pullup", short(net), "no pull-up resistor on this board" + (" or the mated board" if mates else "")
            continue
        r_eff = 1 / sum(1 / v for v in vals) if all(vals) else 0.0
        if not 700 <= r_eff <= 12000:
            yield "VIOLATION", "i2c-pullup", short(net), f"effective pull-up {r_eff:.0f} ohm is outside 0.7-12 kohm"


def check_mates(d: Netlist, mates: list[tuple[Netlist, dict[str, str]]]):
    """Both sides of a board connector: the same pin should carry the same net name."""
    def alike(a: str, b: str) -> bool:
        """SCL and M_SCL, 5V and +5V; never +12V and -12V or D+ and D-."""
        def norm(n: str) -> str:
            n = n.upper()
            n = re.sub(MINUS, lambda m: m[0].replace("-", "_MINUS_"), re.sub(r"^\+", "", n))
            n = re.sub(r"\+(?=$|[_/ .])", "_POS", re.sub(r"-(?=$|[_/ .])", "_NEG", n))
            return re.sub(r"\W+", "_", n).strip("_")
        a, b = sorted((norm(n) for n in (a, b)), key=len)
        return a == b or bool(a) and b.endswith("_" + a) and not b.endswith("MINUS_" + a)

    for other, mapping in mates:
        for ref, far in mapping.items():
            if not d.pins.get(ref) or not other.pins.get(far):
                raise Uncheckable(f"--mate {ref}:{far}: no such connector")
            differ, loose = [], lambda n: n.startswith("unconnected")
            pins = sorted(set(d.pins[ref]) & set(other.pins[far]), key=lambda p: (len(p), p))
            for pin in pins:
                a, b = d.pins[ref][pin][0], other.pins[far][pin][0]
                if d.is_gnd(a) != other.is_gnd(b) and not loose(a) and not loose(b) and (d.is_supply(a) or other.is_supply(b)):
                    yield "VIOLATION", "mate-ground", ref, f"pin {pin} is {short(a)} here and {short(b)} on {far} of the other board: a supply meets ground"
                elif d.is_gnd(a) != other.is_gnd(b) and not loose(a) and not loose(b) and (line := short(b) if d.is_gnd(a) else short(a)) and not line.startswith("Net-(") and not re.search(r"DET|PRES|SENS|ID|CFG|CONF|SEL|STRAP|BOOT|ADDR|EN$|PLUG|SHIELD|CHASSIS|EARTH", line, re.I):
                    nl, net = (other, b) if d.is_gnd(a) else (d, a)  # an input may be grounded on purpose over there, a driven line or a bus may not
                    hurt = _i2c_role(line) or any(t.startswith(("output", "power_out", "tri_state")) for *_, t in nl.net[net])
                    yield ("VIOLATION" if hurt else "REVIEW"), "mate-ground", ref, f"pin {pin} is {short(a)} here and {short(b)} on {far} of the other board: a signal is held at ground" + ("" if hurt else "; right for an address, a mode, or a detect line")
                elif not alike(short(a), short(b)) and not (loose(a) and loose(b)):
                    differ.append(f"{pin} ({'open' if loose(a) else short(a)} / {'open' if loose(b) else short(b)})")
            if differ:
                yield "REVIEW", "mate-names", ref, f"{len(differ)} of {len(pins)} pins carry another name on {far} of the other board: {', '.join(differ[:6])}" + (f" and {len(differ) - 6} more" if len(differ) > 6 else "")


def check_pin_types(d: Netlist):
    """Symbols whose pins are all 'passive' pass ERC whatever is wired to them."""
    kinds = {r: {t.split("+")[0] for n, _, t in d.pins[r].values()} for r in d.value if d.is_a(r, "U") and len(d.pins.get(r, ())) >= 6}
    if mute := sorted((r for r, k in kinds.items() if k and k <= {"passive", "unspecified"}), key=lambda r: (len(r), r)):
        yield "REVIEW", "pin-types", mute[0], f"{len(mute)} of {len(kinds)} chips have only 'passive' pins in their symbols ({', '.join(mute[:12])}{' ...' if len(mute) > 12 else ''}): ERC and the rules that read pin types cannot judge them, so their pins must be read one by one (ledger.py)"


def check_unfed(d: Netlist):
    """Supply-named pins whose net holds nothing but capacitors: the output of a regulator inside the chip, or an input that somebody forgot to feed."""
    found = []
    for ref in sorted(d.value, key=lambda r: (len(r), r)):
        if d.is_a(ref, "U"):
            for net in sorted({n for n, fn, t in d.pins[ref].values() if re.fullmatch(r"[ADP]?V(CC|DD|IN|BAT|SUP)\w*|V(S|M|INA)|V\+", fn, re.I) and not t.startswith(("output", "power_out")) and not d.is_gnd(n)}):
                rest = [r for r, *_ in d.net[net] if r != ref and not d.is_a(r, "TP")]
                if rest and all(d.is_a(r, "C") for r in rest):
                    found.append(f"{ref} " + "/".join(sorted({fn for n, fn, _ in d.pins[ref].values() if n == net})))
    if found:
        yield "REVIEW", "unfed-supply", found[0].split()[0], f"{len(found)} supply pin(s) reach only capacitors: {', '.join(found[:10])}{' ...' if len(found) > 10 else ''}. Right for the output of a regulator inside the chip, otherwise nothing feeds them"


def check_usb(d: Netlist):
    """USB-C Rd/Rp on CC pins, and D+/D- continuity by pin function and net name."""
    def role(text: str) -> str | None:
        t = text.upper()
        if re.search(r"CSI|DSI|MIPI|LVDS|DDR|HDMI|TMDS|EDP|PCIE|CAM", t):
            return None
        end = r"\d?(?:_(?:R|CON|CONN|ESD|F|C|IC|MCU))?$"
        if re.search(r"(?:^|[^A-Z]|^U)(?:USB_?)?D(?:\d?\+|P)" + end, t):
            return "D+"
        return "D-" if re.search(r"(?:^|[^A-Z]|^U)(?:USB_?)?D(?:\d?-|N|M)" + end, t) else None

    for ref in d.value:
        cc = {fn: net for net, fn, _ in d.pins[ref].values() if fn in ("CC1", "CC2")}
        if d.is_a(ref, "J") and len(cc) == 2 and cc["CC1"] == cc["CC2"]:
            yield "VIOLATION", "usb-c-cc", ref, "CC1 and CC2 are tied together: each needs its own 5.1 kohm (e-marked cables fail otherwise)"
        for pin, (net, fn, _) in d.pins[ref].items():
            if re.fullmatch(r"CC[12]?", fn) and d.is_a(ref, "J"):
                line = [net] + [x for r, *_ in d.net[net] if d.is_a(r, "R") and (v := ohms(d.value[r])) is not None and v <= 100 for x in d.others(r, net) if not d.is_gnd(x)]
                vals = [(ohms(d.value[r]), r, x) for n in line for r, *_ in d.net[n] if d.is_a(r, "R") for x in d.others(r, n) if x not in line]
                if any(d.is_a(r, "U") for n in line for r, *_ in d.net[n]):
                    continue  # a port controller terminates CC
                if not vals:
                    yield "VIOLATION", "usb-c-cc", ref, f"pin {pin} ({fn}) has no resistor: a USB-C source will not turn on VBUS"
                for v, r, x in vals:
                    if v is not None and not d.is_gnd(x) and not any(abs(v - rp) <= 0.06 * rp for rp in (56e3, 36e3, 22e3, 12e3, 10e3, 4.7e3)):
                        yield "VIOLATION", "usb-c-cc", r, f"{d.value[r]} from {fn} to {d.sheet_short(x)} is neither Rd nor a standard Rp"
                    if d.is_gnd(x) and v is not None and not 4590 <= v <= 5610:
                        yield "VIOLATION", "usb-c-cc", r, f"{d.value[r]} on {fn}: a sink needs Rd = 5.1 kohm on each CC pin"
            a, b = role(fn), role(short(net))
            if a and b and a != b and not d.is_a(ref, "J"):
                pairs = [(x, y) for n, f, _ in d.pins[ref].values() if (x := role(f)) and (y := role(short(n)))]
                if re.search(r"switch|\bmux|ESD|protect|common.?mode|choke|filter|TVS", f"{d.value[ref]} {d.about[ref]}", re.I) and len(pairs) > 2 and all(x != y for x, y in pairs):
                    continue  # both lines enter and leave crossed: nothing is swapped behind it
                if re.search(r"\bhub\b|USB(2[45]|5[57]|7[02])\d\d|GL85\d|FE1\.1|TUSB[248]0", f"{d.value[ref]} {d.about[ref]}", re.I) or re.search(r"DN_?D[PM]\d", fn):
                    yield "REVIEW", "usb-swapped", ref, f"pin {pin} ({fn}) is on net {short(net)}: many hubs can turn a port round, if their straps or configuration say so"
                    continue
            if a and b and a != b:
                yield "VIOLATION", "usb-swapped", ref, f"pin {pin} ({fn}) is on net {short(net)}"


def check_usb_path(d: Netlist):
    """From the connector through resistors and chokes to the chip: D+ must arrive at D+ also when the net names do not tell."""
    side = lambda f: "D+" if re.fullmatch(r"(USB\d?_?)?D(\+|P)\d?", f, re.I) else "D-" if re.fullmatch(r"(USB\d?_?)?D(-|M|N)\d?", f, re.I) else None
    fixed = [(r"STM32", "PA12", "PA11"), (r"ESP32-?S3", "(GPIO|IO)20", "(GPIO|IO)19"), (r"ESP32-?C3", "(GPIO|IO)19", "(GPIO|IO)18")]  # pins that carry USB and are named after the port

    def at_chip(r: str, f: str) -> str | None:
        for chip, plus, minus in fixed:
            if re.match(chip, d.value[r], re.I) and side(f) is None:
                return "D+" if re.fullmatch(plus + r"(/.*)?", f) else "D-" if re.fullmatch(minus + r"(/.*)?", f) else None
        return side(f)

    esd = lambda r: bool(re.search(r"USBLC6|\bESD\b|TPD\dE|PRTR|SRV05", f"{d.value[r]} {d.about[r]}", re.I))
    for ref in d.value:
        if not d.is_a(ref, "J"):
            continue
        for pin, (net, fn, _) in sorted(d.pins[ref].items()):
            want, line = side(fn), [net]
            if re.search(r"CSI|DSI|MIPI|LVDS|HDMI|CAM|RS-?485|\b485", f"{short(net)} {d.value[ref]} {d.about[ref]}", re.I):
                continue
            if not want or net.startswith("unconnected") or (named := side(re.split(r"[/_.]", short(net))[-1])) and named != want:
                continue  # check_usb has named it already
            for n in line:
                line += [x for r, *_ in d.net[n] if d.is_a(r, "R") and (v := ohms(d.value[r])) is not None and v <= 100 or d.is_a(r, "(L|FB)") and len(d.pins[r]) == 2 for x in d.others(r, n) if x not in line and not d.is_gnd(x)]
                line += [x for r, _, f, _ in d.net[n] if f and d.is_a(r, "(U|D)") and esd(r) if re.search(r"\d", f) and len(d.pins[r]) >= 5 and sum(g == f for _, g, _ in d.pins[r].values()) == 2 for x, g, _ in d.pins[r].values() if g == f and x not in line and not d.is_gnd(x) and not x.startswith("unconnected")]  # in at one pin and out at its twin
            wrong = [(r, f) for n in line for r, _, f, _ in d.net[n] if d.is_a(r, "U") and at_chip(r, f) not in (None, want) and not re.search(r"\bhub\b|switch|\bmux|ESD|protect", f"{d.value[r]} {d.about[r]}", re.I)]
            if wrong:
                yield "VIOLATION", "usb-crossed", ref, f"pin {pin} ({fn}) arrives at {wrong[0][0]} pin {wrong[0][1]}"


def check_power_parts(d: Netlist, rails: dict):
    table = [(re.compile(f"(?:{k})$"), v) for k, v in rails.items()]
    volts = lambda net: next((float(v[1]) for rx, v in table if rx.match(short(net))), None)
    nominal = lambda net: next(((float(v[0]) + float(v[1])) / 2 if float(v[0]) > 0.8 * float(v[1]) else float(v[1]) / 1.09 for rx, v in table if rx.match(short(net))), None)
    for ref in d.value:
        if d.is_a(ref, "D"):
            k, a = d.by_function(ref, "K"), d.by_function(ref, "A")
            text = f"{d.value[ref]} {d.about[ref]}"
            one_way = re.match(r"(?:SMAJ|SMBJ|SMCJ|SMDJ|P6SMB|P4SMA|SMF)\d+(?:\.\d+)?A", d.value[ref], re.I)
            if k and a and d.is_gnd(k) and not d.is_gnd(a) and (one_way or re.search(r"\bTVS\b", text)) and not re.search(r"\dCA|bidir", text, re.I):
                yield "VIOLATION", "tvs-reversed", ref, f"unidirectional clamp has its cathode on ground and anode on {d.sheet_short(a)}: conducts forward"
        if d.is_a(ref, "Q") and fet_type(d, ref) == "P":
            s, dr = d.by_function(ref, "S"), d.by_function(ref, "D")
            if s and dr and dr not in d.fed_by_name and d.is_supply(dr) and (not d.is_supply(s) or s in d.fed_by_name):
                yield "REVIEW", "pmos-body-diode", ref, f"drain on supply {short(dr)}: body diode always conducts (correct only for reverse-polarity protection)"
        if not d.is_a(ref, "U"):
            continue
        for pin, (net, fn, typ) in d.pins[ref].items():
            peers = [n for n in d.net[net] if n[0] != ref and not n[0].startswith("TP")]
            strap = fn.startswith("BOOT") and any(re.fullmatch(r"N?RST|NRESET|SWDIO|(?:P[A-H]|GPIO|IO)\d+.*", f) for _, f, _ in d.pins[ref].values())  # a driver with a controller inside
            if not strap and BOOT_PIN.fullmatch(fn) and re.search(r"SW|LX|PH|SH_?A", " ".join(f for _, f, _ in d.pins[ref].values())):
                leg = fn[-1] if re.fullmatch(r"(V?BST|BOOT|BOOST|CB)_?[A-D1-4]", fn) and any(SWITCH_NODE.fullmatch(f) and f[-1] == fn[-1] for _, f, _ in d.pins[ref].values()) else ""  # BST_B belongs to SH_B
                switch = {n for n, f, _ in d.pins[ref].values() if SWITCH_NODE.fullmatch(f) and (not leg or f[-1] == leg)}
                near = [net] + [x for r, *_ in peers if d.is_a(r, "R") and (v := ohms(d.value[r])) is not None and v <= 100 for x in d.others(r, net)]  # a small resistor for EMI is common
                caps = [(r, x) for n in near for r, *_ in d.net[n] if d.is_a(r, "C") for x in d.others(r, n)]
                if not caps:
                    yield "VIOLATION", "bootstrap", ref, f"pin {pin} ({fn}) has no bootstrap capacitor"
                elif switch and not any(x in switch or any(y in switch for r, *_ in d.net[x] if d.is_a(r, "R") and (v := ohms(d.value[r])) is not None and v <= 100 for y in d.others(r, x)) for _, x in caps):
                    yield "VIOLATION", "bootstrap", ref, f"pin {pin} ({fn}): {caps[0][0]} goes to {short(caps[0][1])} instead of the switch node, so the high-side switch cannot turn on"
            if re.fullmatch(r"~?\{?(?:EN|ENABLE|CHIP_PU|N?RST|N?RESET|RESETN|SHDN)\}?N?", fn, re.I) and "output" not in typ and not d.is_gnd(net) and not d.is_supply(net):
                holds = [r for r, _, f, t in peers if d.letter(r) in "RUQJSKDPXC" and not d.is_a(r, "C") and not (d.is_a(r, "D") and all(x == net or d.is_gnd(x) or f2 == "K" and d.is_supply(x) for x, f2, _ in d.pins[r].values())) or "output" in t]  # a clamp to ground holds nothing
                own = next((f for n, f, _ in d.pins[ref].values() if n == net and re.fullmatch(r"V(?:INA|REG\w?|REF\w?|DRV|L)|INTVCC|LDO\w*|1V8|3V3(?:OUT)?", f, re.I)), None)
                if not holds and own:  # the datasheet of the TPS63020 draws VINA with a capacitor only, and EN joined to it
                    yield "REVIEW", "floating-control", ref, f"pin {pin} ({fn}) is held by nothing but {own} of the same chip: right only if the chip feeds that pin itself, see its datasheet"
                elif not holds and "no_connect" in typ:
                    yield "REVIEW", "floating-control", ref, f"pin {pin} ({fn}) is left open on purpose: right only if the datasheet names a pull inside the chip"
                elif not holds and re.search(r"RST|RESET", fn, re.I) and (peers or typ == "passive"):
                    if not re.search(r"(STM32|GD32|CH32|AT32|APM32|N32)\w", f"{d.value[ref]} {d.about[ref]}") or not peers:  # these have a pull-up inside, and the maker draws a capacitor only
                        yield "REVIEW", "floating-control", ref, f"pin {pin} ({fn}) has no pull resistor or driver" + (" (only a capacitor)" if peers else "") + ": right only if the datasheet names a pull-up inside the chip"
                elif not holds:
                    yield "VIOLATION", "floating-control", ref, f"pin {pin} ({fn}) has no pull resistor or driver" + (" (only a capacitor)" if peers else "")
            if re.fullmatch(r"V?FB\d?|ADJ|VSENSE", fn):
                legs = [(ohms(d.value[r]), x) for r, *_ in d.net[net] if d.is_a(r, "R") for x in d.others(r, net)]
                low = [v for v, x in legs if d.is_gnd(x) and v]
                high = [(v, x) for v, x in legs if not d.is_gnd(x) and v and volts(x)]
                if len(low) == 1 and len(high) == 1:
                    vref = nominal(high[0][1]) / (1 + high[0][0] / low[0])
                    if not 0.38 <= vref <= 2.6:
                        yield "VIOLATION", "feedback", ref, f"divider {high[0][0]:g}/{low[0]:g} ohm needs a {vref:.2f} V reference to give {short(high[0][1])}: no common regulator has that"
                    else:
                        yield "REVIEW", "feedback", ref, f"divider implies V_ref about {vref:.2f} V for {short(high[0][1])}; confirm in the datasheet"


def check_channels(d: Netlist):
    """Among >= 3 identical transistors, flag the ones whose surroundings differ from the majority."""
    def signature(ref: str):
        out = []
        for pin, (net, fn, _) in sorted(d.pins[ref].items()):
            if d.is_gnd(net):
                out.append((fn or pin, "GND"))
            elif len(d.net[net]) > 9:
                out.append((fn or pin, "BUS"))
            else:
                near = []
                for r, _, f2, _ in d.net[net]:
                    if r == ref or r.startswith("TP"):
                        continue
                    near.append((re.sub(r"\d+$", "", r), d.value[r], f2 if d.letter(r) in "QD" else ""))
                    if d.is_a(r, "R") or d.is_a(r, "C"):
                        near += [("via " + d.value[r], "GND" if d.is_gnd(x) else "BUS" if len(d.net[x]) > 9 else "net", "") for x in d.others(r, net)]
                out.append((fn or pin, tuple(sorted(near))))
        halves: dict[str, list] = defaultdict(list)
        for name, near in out:  # the two transistors of one package may change places
            halves[name[-1] if len(name) == 2 and name[-1] in "12" else ""].append((name[:1] if len(name) == 2 and name[-1] in "12" else name, near))
        if set(halves) >= {"1", "2"}:
            pair = sorted((halves["1"], halves["2"]), key=lambda v: str(sorted(v, key=str)))
            return tuple(sorted({(f"{side}{name}", near) for side, rows in zip(("a:", "b:", ""), (*pair, halves[""])) for name, near in rows}, key=str))
        return tuple(sorted(set(out)))

    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for ref in d.value:
        if d.is_a(ref, "Q"):
            groups[d.value[ref], d.footprint[ref]].append(ref)
    for (value, _), refs in groups.items():
        if len(refs) < 3:
            continue
        sig = {r: signature(r) for r in refs}
        major, n = Counter(sig.values()).most_common(1)[0]
        if n <= len(refs) / 2:
            continue
        for r in refs:
            if sig[r] != major:
                work = lambda s: {x[0] for _, near in s if isinstance(near, tuple) for x in near if x[0] not in ("R", "C", "D") and not x[0].startswith("via ")}
                flat = lambda s: Counter(str(x) for _, near in s for x in (near if isinstance(near, tuple) else [near]))
                mine, theirs = flat(sig[r]), flat(major)
                if sum((mine | theirs).values()) >= 6 and sum((mine & theirs).values()) < 0.5 * sum((mine | theirs).values()):  # one wrong part leaves the rest of a channel alike
                    yield "REVIEW", "channel-differs", r, f"is wired quite differently from the {n} equal {value} channels: if it is meant to be one of them, compare it by hand"
                    continue
                if work(sig[r]) - work(major):  # it drives something else: a buzzer between five valves is no odd channel
                    yield "REVIEW", "channel-differs", r, f"serves another purpose than the {n} equal {value} channels ({', '.join(sorted(work(sig[r]) - work(major)))}), so it was not compared with them"
                    continue
                pins = sorted({p for p, _ in set(sig[r]) ^ set(major)})
                if not theirs - mine:
                    yield "REVIEW", "channel-differs", r, f"has everything the {n} other {value} channels have and something more at pin(s) {', '.join(pins)}"
                    continue
                yield "VIOLATION", "channel-differs", r, f"differs from {n} other {value} channels at pin(s) {', '.join(pins)}"


def check_voltage(d: Netlist, rails: dict, bom: dict[str, str], stat: Counter):
    table = [(re.compile(f"(?:{k})$"), v) for k, v in rails.items()]

    def known(net: str):
        if d.is_gnd(net):
            return 0.0, 0.0
        return next(((float(v[0]), float(v[-1])) for rx, v in table if rx.match(d.sheet_short(net))), None)

    working = lambda net: next((float(v[1]) for rx, v in table if rx.match(d.sheet_short(net))), 0.0)

    def divider(net: str):
        """Voltage of an unloaded resistor divider between known rails."""
        legs = [(ohms(d.value[r]), d.others(r, net)) for r, *_ in d.net[net] if d.is_a(r, "R")]
        if len(legs) < 2 or any(not o or len(x) != 1 or known(x[0]) is None for o, x in legs):
            return None
        if any(d.letter(r) in "LQ" or (d.letter(r) == "U" and t not in ("input", "bidirectional")) for r, _, _, t in d.net[net]):
            return None
        g = sum(1 / o for o, _ in legs)
        lo, hi = (sum(known(x[0])[i] / o for o, x in legs) / g for i in (0, 1))
        return lo, hi

    for ref in d.value:
        if m := TVS.match(d.value[ref]):
            for net in {n for n, _, _ in d.pins[ref].values()}:
                v = working(net)
                if v > 0 and float(m[1]) < 0.9 * v:
                    yield "VIOLATION", "tvs-standoff", ref, f"{d.value[ref]} stands off {m[1]} V but {short(net)} reaches {v:g} V in normal use"
        if not d.is_a(ref, "C") or len(d.pins[ref]) != 2:
            continue
        stat["total"] += 1
        a, b = [n for n, _, _ in d.pins[ref].values()]
        va, vb = known(a) or divider(a), known(b) or divider(b)
        rating = re.search(r"(\d+(?:[.,]\d+)?)\s*V(?:DC)?\b", d.value[ref]) or re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*V(?:DC)?\b", bom.get(ref, ""))
        if not va or not vb:
            stat["net voltage unknown"] += 1
            continue
        if not rating:
            stat["rating unknown"] += 1
            continue
        stat["checked"] += 1
        stress, limit = max(va[1] - vb[0], vb[1] - va[0]), float(rating[1].replace(",", "."))
        text = f"{d.value[ref]} {bom.get(ref, '')} {d.footprint[ref]}"
        tantalum = bool(re.search(r"tant|CP_EIA", text, re.I))
        if stress > limit:
            yield "VIOLATION", "cap-voltage", ref, f"{stress:.1f} V across a {limit:g} V part"
        elif stress > (0.5 if tantalum else 0.8) * limit:
            yield "REVIEW", "cap-voltage", ref, f"{stress:.1f} V is {100 * stress / limit:.0f}% of the {limit:g} V rating ({'tantalum: keep <= 50%' if tantalum else 'keep <= 80%, and check DC-bias loss'})"


def read_bom(path: str) -> dict[str, str]:
    text = Path(path).read_text(encoding="utf-8-sig")
    try:
        dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    out: dict[str, str] = {}
    for row in csv.DictReader(text.splitlines(), dialect=dialect):
        key = next((k for k in row if k and re.fullmatch(r"designators?|refs?|references?", k.strip(), re.I)), None)
        if not key:
            raise Uncheckable("BOM has no Designator/Reference column")
        for r in re.split(r"[,\s]+", row[key] or ""):
            if r:
                out[r] = " ".join(v for k, v in row.items() if k and k != key and isinstance(v, str))
    return out


NOT_POLAR = re.compile(r"un-?polari[sz]ed|non-?_? ?polar|bi-?polar|(?<![A-Z])[NB]P(?![A-Z])", re.I)
POLAR = re.compile(r"(?:^|[:_-])CP\d?_|C_?Pol_|[-_]POLAR\b|polari[sz]ed|electrolytic|tantal|c_tant|_tant_", re.I)


def check_polarised(d: Netlist, rails: dict):
    """Electrolytic and tantalum capacitors: + must be the higher side. Only names that leave no doubt make a violation, the rest is a question."""
    table = [(re.compile(f"(?:{k})$"), v) for k, v in rails.items()]

    volts = lambda net: (0.0, 0.0) if d.true_gnd(net) else next(((float(v[0]), float(v[1])) for rx, v in table if rx.match(short(net))), None)

    def sign(net: str) -> tuple[int, bool] | None:
        """Above, at, or below ground, and whether that is certain."""
        if v := volts(net):
            return None if v[0] < 0 < v[1] else (1 if v[1] > 0 else -1 if v[0] < 0 else 0, True)
        name = d.sheet_short(net)
        if re.fullmatch(r"0(?:\.0+)?V0*[AD]?", name, re.I):
            return 0, True
        if re.fullmatch(r"\+?\d+(?:\.\d+)?V\d*[AD]?|\+\d+(?:\.\d+)?V\d*_(?!N$|NEG|MINUS)\w+|VCC[AD]?|VDD[AD]?|VBUS|VIN|VSYS|VMOT|V?BATT?\(?\+\)?|VBATT?", name, re.I):
            return 1, True
        if re.fullmatch(r"-\d+(?:\.\d+)?V\d*[AD]?|VEE|VNEG|V-", name, re.I):
            return -1, True
        if re.search(r"NEG|VEE|V_?N_?\d|(?:^|_)(?:[NM]_?|MINUS_?|-)\d+V|\dV\d*(?:N|_?MINUS)$|V\d+_?MINUS$", name, re.I):
            return -1, False
        if re.search(r"[A-Z]-\d|[+-]$|PLUS|MINUS|_N$|OFF|BIAS|INV|COM|V[GS]L|VSN|CAP", name, re.I):
            return None  # one end of a pair, or a rail that may be negative
        fed = any(re.fullmatch(r"[AD]?V(?:CC|DD)\w?", fn) for r, _, fn, _ in d.net[net] if d.is_a(r, "U"))
        return (1, False) if fed or LIVE_NAME.match(name) or re.match(r"(?:\w*_)?[ADP]?V(?:[A-Z]{2,}|_?P?\d)", name, re.I) else None

    stem = lambda net: (m := re.fullmatch(r"(.+?)_?\(?(\+|-|PLUS|MINUS)\)?", d.sheet_short(net), re.I)) and (m[1].upper(), m[2].upper() in ("+", "PLUS"))
    for ref in d.value:
        pins = d.pins[ref]
        text = f"{d.footprint[ref]} {d.about[ref]} {d.value[ref]}"
        if not d.is_a(ref, "C") or len(pins) != 2 or NOT_POLAR.search(text) or not POLAR.search(text):
            continue
        mark = lambda p, words: p in words or pins[p][1].upper() in words
        plus = [p for p in pins if mark(p, ("+", "P", "POS", "POSITIVE", "A", "ANODE"))]
        minus = [p for p in pins if mark(p, ("-", "N", "NEG", "NEGATIVE", "K", "CATHODE"))]
        named = len(plus) == 1 or len(minus) == 1
        if not named and set(pins) != {"1", "2"}:
            continue
        up = plus[0] if len(plus) == 1 else next(p for p in pins if p != minus[0]) if named else "1"
        high, low = pins[up][0], next(net for p, (net, _, _) in pins.items() if p != up)
        a, b, pair, va, vb = sign(high), sign(low), (stem(high), stem(low)), volts(high), volts(low)
        under = va[1] <= vb[0] and va != vb if va and vb else bool(a and b and a[0] < b[0])
        where = f"{d.value[ref]}: + (pin {up}) is on {d.sheet_short(high)}, - on {d.sheet_short(low)}"
        crossed = bool(pair[0] and pair[1] and pair[0][0] == pair[1][0] and pair[1][1] and not pair[0][1])  # + on BAT-, - on BAT+
        if crossed or under:
            poles = named or re.search(r"(?:^|:)Capacitor_\w+:CP\d?_", d.footprint[ref])
            sure = poles and (crossed or bool(va and vb) or a[1] and b[1])
            yield "VIOLATION" if sure else "REVIEW", "cap-reversed", ref, where + ("" if sure else "; right only if that net is below ground" if poles else "; right only if pin 1 of this footprint is the minus end")
        elif b is None and d.true_gnd(high) and high != low:
            yield "REVIEW", "cap-reversed", ref, where + ": right only if that net stays below ground"


SPI_PORTS = {**dict.fromkeys(("PA6", "PB4", "PB14", "PC11"), "MISO"), **dict.fromkeys(("PA7", "PB5", "PB15", "PC12"), "MOSI")}  # the usual ones, the same on all STM32
CHIP_SELECT = re.compile(r"(?:^|[^A-Z])(?:N?S?CS[NB]?|N?SS|N?SCS|SEN)(?![A-Z])", re.I)
SPI_CLOCK = re.compile(r"(?:^|[^A-Z])S?P?I?_?(?:S?CLK|SCK)(?![A-Z])", re.I)
SPI_MASTER = re.compile(r"ADUM[34]15\d|bridge|\bUSB\b|FPGA|CPLD|\bhost\b|^(FT\d|CP21|CH34|MCP22|ICE40|ECP5|XC\d)", re.I)


def check_spi(d: Netlist):
    """Data lines of SPI between a chip and the name of the net, or between two chips: MISO and MOSI must not change places."""
    def spoken(text: str) -> str | None:
        has = lambda words: bool(re.search(rf"(?:^|[^A-Z])(?:{words})(?![A-Z])", text, re.I))
        a, b = has("MISO|CIPO|POCI"), has("MOSI|COPI")
        if not a and not b and re.search(r"(?:^|[^A-Z])PICO\d?$", text, re.I):  # PICO_MISO is a line of a Raspberry Pi Pico
            return "MOSI"
        return None if a == b else "MISO" if a else "MOSI"

    stm = lambda r: bool(re.match(r"STM32|GD32F|AT32F", d.value[r], re.I))
    turns = lambda r: bool(re.match(r"STM32(H|U|WBA|N|C|MP)", d.value[r], re.I))  # SPI units that can exchange the two pins by a register
    names = {r: [f for _, f, _ in d.pins[r].values()] for r in d.value if d.is_a(r, "(U|J)")}
    control = {r for r in names if stm(r) or any(PORT_PIN.match(n) and not re.match(r"IO_?[0-3]\b", n) or re.match(r"R[A-G]\d", n) for n in names[r])}
    slave = {r for r in names if d.is_a(r, "U") and r not in control and any(CHIP_SELECT.search(n) for n in names[r]) and any(SPI_CLOCK.search(n) for n in names[r]) and not SPI_MASTER.search(d.value[r]) and not SPI_MASTER.search(d.about[r])}

    def role(ref: str, fn: str) -> tuple[str, int] | None:
        """(line, how plainly it is said): 2 the pin says it, 1 a data input or output of a chip with a select pin, 0 DIN or DOUT, which may be audio."""
        if re.search(r"SDA|SCL", fn, re.I):
            return None
        if said := spoken(fn):
            return said, 2
        if d.is_a(ref, "J"):  # a memory card socket
            words = {"DAT0": "MISO", "CMD": "MOSI"}
            return next(((w, 2) for k, w in words.items() if re.search(rf"(?:^|[^A-Z]){k}\b", fn, re.I)), None) if any(re.search(r"DAT0\b", n, re.I) for n in names[ref]) else None
        if stm(ref):
            return (w, 2) if (m := re.search(r"(?<![A-Z0-9])P[A-K]\d{1,2}(?!\d)", fn)) and (w := SPI_PORTS.get(m[0])) else None
        if ref not in slave:
            return None
        parts = set(re.split(r"[/(), ]+", fn.upper()))
        for out, into, rank in (({"SDO", "DO", "SO"}, {"SDI", "DI", "SI"}, 1), ({"DOUT"}, {"DIN"}, 0)):
            if bool(parts & out) != bool(parts & into):
                return "MISO" if parts & out else "MOSI", rank
        return None

    for ref in slave:
        lanes = {int(m[1]): (fn, net) for net, fn, _ in d.pins[ref].values() if len(d.pins[ref]) <= 24 and (m := re.search(r"\b(?:S?IO|DQ)_?([0-3])\b", fn))}  # a memory with more pins may have its data lines in any order
        at = {k: int(m[1]) for k, (_, net) in lanes.items() if (m := re.search(r"(?:^|[^A-Z0-9])(?:S?IO|D|DQ|SD|QD|DATA)_?([0-3])(?:_R)?$", short(net), re.I))}
        off = [lanes[k] for k in at if at[k] != k]
        if off and set(at) == set(at.values()) == {0, 1, 2, 3}:  # the same four numbers in another order, not the port numbers of a controller
            yield "VIOLATION", "spi-crossed", ref, ", ".join(f"pin {fn} is on net {short(net)}" for fn, net in off) + ": the data lines have changed places"
    known: dict[tuple[str, ...], list[tuple[str, str, str, int]]] = {}  # a line with the nets behind its small series resistors
    for net in d.net:
        if net.startswith("unconnected") or d.is_gnd(net):
            continue
        line = [net]
        for n in line:
            line += [x for r, *_ in d.net[n] if d.is_a(r, "R") and len(d.pins[r]) == 2 and (v := ohms(d.value[r])) is not None and v <= 100 for x in d.others(r, n) if x not in line and not d.is_gnd(x) and not LIVE_NAME.match(short(x))]
        if any(re.search(r"I2S|TDM", n, re.I) for n in line):
            continue
        said = [(r, fn, *w) for n in sorted(line) for r, _, fn, _ in d.net[n] if r in names and (w := role(r, fn))]
        both = {x[0] for x in said if any(x[0] == y[0] and x[2] != y[2] for y in said)}  # input and output of one chip joined: three wires, on purpose
        if said := [x for x in said if x[0] not in both]:
            known[tuple(sorted(line))] = said
    wrong: dict[tuple[str, str], list[tuple[str, str, str, bool]]] = defaultdict(list)
    for line, said in known.items():
        called = lambda n: None if short(n).startswith("Net-(") else spoken(short(n))
        at = next((n for n in line if called(n)), None)
        label, kinds, free = at and called(at), {x[2] for x in said}, any(turns(x[0]) for x in said)
        if label and kinds == {"MISO", "MOSI"} - {label} and len({x[0] for x in said}) > 1 and any(x[0] not in slave for x in said):
            yield "REVIEW", "spi-names", said[0][0], f"net {short(at)} joins the {kinds.pop()} pins of {', '.join(sorted({x[0] for x in said}))}: the wiring is right, the name says the opposite"
        elif label:
            bus = re.sub(r"MISO|MOSI|CIPO|COPI|POCI|PICO", "", short(at), flags=re.I)
            for r, fn, w, _ in said:
                if w != label:
                    wrong[r, bus].append((fn, w, f"net {short(at)}", free))
        elif len(kinds) == 2 and any(x[3] == 2 for x in said) and any(x[0] not in slave for x in said) and (plain := [x for x in said if x[3]]) and len({x[2] for x in plain}) == 2:  # without a plain MISO or MOSI it may be a chain
            r, fn, w, _ = next((x for x in plain if x[0] not in control), plain[0])
            other = next(x for x in plain if x[2] != w)
            wrong[r, ""].append((fn, w, f"{other[0]} pin {other[1]}", free))
    for (ref, _), rows in sorted(wrong.items()):
        where = ", ".join(f"pin {fn} is on {at}" for fn, _, at, _ in rows)
        free = any(x[3] for x in rows)
        if len({x[1] for x in rows}) == 2 and not free:
            yield "VIOLATION", "spi-crossed", ref, f"{where}: MISO and MOSI have changed places"
        else:
            yield "REVIEW", "spi-crossed", ref, f"{where}: right only if {'the firmware exchanges the two pins' if free else 'this chip is the master, or sits in a chain'}"


def all_rules(d: Netlist, mates: list, rails: dict, settled: "set[str] | frozenset[str]" = frozenset()) -> list[tuple[str, str, str, str]]:
    """Every rule that needs the wiring only. This command and the board graph both run this list, so that no rule exists in one of them alone."""
    return [*check_supply_pins(d), *check_single_pins(d), *check_fets(d), *check_fet_sides(d), *check_fet_pairs(d), *check_transistor_pins(d), *check_reset_levels(d, settled), *check_packs(d), *check_boot_pins(d, settled), *check_i2c(d, mates),
            *check_mates(d, mates), *check_pin_types(d), *check_unfed(d), *check_usb(d), *check_usb_path(d), *check_power_parts(d, rails), *check_channels(d), *check_polarised(d, rails), *check_spi(d)]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("netlist")
    ap.add_argument("--rails", help="JSON: net-name regex -> [min, max] volts; enables voltage checks")
    ap.add_argument("--bom", help="CSV with a Designator column; ratings such as '50V' are read from the other columns")
    ap.add_argument("--mate", nargs="+", action="append", default=[], metavar=("XML", "THIS:OTHER"), help="Mated board netlist and connector pairs")
    ap.add_argument("--min-coverage", type=float, default=0.0, help="Return 2 if fewer than this %% of capacitors could be checked")
    args = ap.parse_args()
    try:
        d = Netlist(args.netlist)
        if not any(d.is_a(r, "(U|IC|Q|D|J|C)") for r in d.value):
            raise Uncheckable("no IC, transistor, diode, connector, or capacitor in the netlist; no rule applies")
        mates = []
        for m in args.mate:
            if len(m) < 2 or any(":" not in p for p in m[1:]):
                raise Uncheckable("--mate needs: other.xml THIS_REF:OTHER_REF [...]")
            mates.append((Netlist(m[0]), dict(p.split(":", 1) for p in m[1:])))
        rails = json.loads(Path(args.rails).read_text(encoding="utf-8")) if args.rails else {}
        if args.rails and (not isinstance(rails, dict) or not rails or any(not isinstance(v, list) or len(v) not in (2, 3) for v in rails.values())):
            raise Uncheckable("rails.json must map a regex to [min, max] or [min, max, surge]")
        stat: Counter = Counter()
        found = all_rules(d, mates, rails)
        if rails:
            found += check_voltage(d, rails, read_bom(args.bom) if args.bom else {}, stat)
    except (Uncheckable, OSError, ValueError, re.error, ET.ParseError) as exc:
        print(f"UNCHECKABLE: {exc}")
        return 2
    for level, rule, ref, text in sorted(set(found), key=lambda f: (f[0] != "VIOLATION", *f[1:])):
        print(f"{level} [{rule}] {ref}: {text}")
    bad = sum(f[0] == "VIOLATION" for f in set(found))
    pct = 100.0 * stat["checked"] / stat["total"] if stat["total"] else 0.0
    if rails:
        gaps = ", ".join(f"{k}: {v}" for k, v in stat.items() if k not in ("total", "checked"))
        print(f"COVERAGE capacitors: {stat['checked']}/{stat['total']} checked ({pct:.0f}%){' | ' + gaps if gaps else ''}")
    else:
        print("COVERAGE capacitors: 0% (no --rails given; voltage limits NOT checked)")
    dnp_note = f" | {len(d.dnp)} DNP excluded" if d.dnp else ""
    print(f"NETLIST RULES (screening, not proof): {len(d.value)} parts{dnp_note} | {bad} violations | {len(set(found)) - bad} to review")
    if bad:
        return 1
    if args.min_coverage > pct:
        print(f"UNCHECKABLE: capacitor coverage {pct:.0f}% is below --min-coverage {args.min_coverage:g}%")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
