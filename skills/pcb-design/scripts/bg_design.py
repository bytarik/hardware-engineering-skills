#!/usr/bin/env python3
"""C8 of the board graph: the designer's own calculations, chip supplies, I2C addresses, reset levels, and limits nobody tied to a part.

Imported by board_graph.py; stdlib only.
A hand calculation is right on the day it is written. Stored as a formula it is repeated with the values of today's netlist.
"""
from __future__ import annotations

import ast
import itertools
import math
import operator
import re
from collections import Counter
from typing import TYPE_CHECKING, Any

from bg_buckboost import behind_shunt, buck_boost_legs, transistors
from netlist_rules import GROUND, PORT_PIN, TVS, Netlist, Uncheckable, _i2c_role, ohms, short, switching_pins

if TYPE_CHECKING:
    from board_graph import BoardGraph, CheckSummary, ComponentNode

OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos}
FUNCTIONS = {"sqrt": math.sqrt, "log": math.log, "exp": math.exp, "abs": abs, "min": min, "max": max, "par": lambda *x: 1.0 / sum(1.0 / v for v in x)}
LOOKUPS = ("v", "lim", "part")
MAX_CORNERS = 12  # 2^12 combinations of tolerances


def part_value(cn: ComponentNode) -> float | None:
    """Value in ohm, farad, henry, or volt (a Zener diode)."""
    from board_graph import parse_si
    if cn.is_a("R"):
        return ohms(cn.value)
    if cn.is_a("C"):
        return parse_si(cn.value, "F")
    if cn.is_a("L"):
        return parse_si(cn.value, "H")
    return zener_volts(cn)


def zener_volts(cn: ComponentNode) -> float | None:
    """12 for BZT52C12 and 5.1 for BZT52C5V1, or limits.vz_v."""
    if not cn.is_a("(D|CR|ZD)"):
        return None
    if cn.limits.get("vz_v"):
        return float(cn.limits["vz_v"])
    m = re.search(r"(?:BZ[A-Z]\d{2}|BZ[A-Z]{2}\d{2}|MM[A-Z]*Z|DDZ)[-_ ]?[BC]?(\d{1,2})(?:V(\d))?(?![\d.])", cn.value.upper())
    return float(f"{m[1]}.{m[2] or 0}") if m else None


def spread(cn: ComponentNode, g: BoardGraph) -> float:
    """Tolerance as a fraction: limits.tol, a percentage in the value, or the usual one of its kind."""
    if cn.limits.get("tol") is not None:
        return float(cn.limits["tol"])
    if m := re.search(r"(\d+(?:[.,]\d+)?)\s*%", cn.value):
        return float(m[1].replace(",", ".")) / 100.0
    kind = "R" if cn.is_a("R") else "C" if cn.is_a("C") else "L" if cn.is_a("L") else "D"
    if kind == "R":
        return float(g.spec["r_tol"]) if g.spec.get("r_tol") is not None else (g.assume("r-tol-1pct", "divider resistors are 1 % parts unless r_tol is given") or 0.01)
    return {"C": 0.1, "L": 0.2, "D": 0.05}[kind]


class Formula:
    """One stored calculation: + - * / **, sqrt log exp abs min max par, part names, v("NET"), lim("U1", "vref"), part("R1@RN1").

    The text is translated once into nested functions that know nothing but these; it is never executed as Python.
    """

    def __init__(self, text: str, g: BoardGraph) -> None:
        self.g, self.ranges, self.gone = g, {}, []
        if len(text) > 500:
            raise Uncheckable("longer than 500 characters")
        try:
            self.run = self._build(ast.parse(text, mode="eval").body)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise Uncheckable(f"cannot be read: {exc}") from exc
        if not self.ranges and not self.gone:
            raise Uncheckable("it names no part, net, or limit, so no change of the circuit could ever fail it")

    def _look_up(self, key: str, span: tuple[float, float] | None) -> Any:
        if span is not None:
            self.ranges[key] = span
        return lambda at: at[key]

    def _part(self, ref: str) -> Any:
        cn = self.g.nodes.get(ref)
        if cn is None:
            self.gone.append(ref)
            return self._look_up(ref, None)
        if (val := part_value(cn)) is None:
            raise Uncheckable(f"the value of {ref} ({cn.value}) is no resistance, capacitance, inductance, or Zener voltage")
        tol = spread(cn, self.g)
        return self._look_up(ref, (val * (1.0 - tol), val * (1.0 + tol)))

    @staticmethod
    def _number(node: ast.AST) -> float | None:
        """A plain number, with or without a sign."""
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            inner = Formula._number(node.operand)
            return None if inner is None else -inner if isinstance(node.op, ast.USub) else inner
        return float(node.value) if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool) else None

    def _build(self, node: ast.AST) -> Any:
        from board_graph import parse_range
        if (num := self._number(node)) is not None:
            return lambda at: num
        if isinstance(node, ast.Name):
            return self._part(node.id)
        if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
            if isinstance(node.op, ast.Pow) and ((power := self._number(node.right)) is None or abs(power) > 8):
                raise Uncheckable("an exponent must be a number from -8 to 8")
            op, left, right = OPERATORS[type(node.op)], self._build(node.left), self._build(node.right)
            return lambda at: op(left(at), right(at))
        if isinstance(node, ast.UnaryOp) and type(node.op) in OPERATORS:
            sign, inner = OPERATORS[type(node.op)], self._build(node.operand)
            return lambda at: sign(inner(at))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            name, words = node.func.id, [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if name in FUNCTIONS and node.args:
                fn, args = FUNCTIONS[name], [self._build(a) for a in node.args]
                return lambda at: float(fn(*(a(at) for a in args)))
            if name in LOOKUPS and len(words) == len(node.args) == (2 if name == "lim" else 1):
                key = f"{name}({', '.join(words)})"
                if name == "part":
                    return self._part(words[0])
                if name == "v":
                    nn = self.g.nets[self.g.resolve_net(words[0])]
                    if nn.v_range is None and not nn.is_gnd:
                        raise Uncheckable(f"nets.{words[0]} has no v_range")
                    return self._look_up(key, nn.v_range or (0.0, 0.0))
                if words[0] not in self.g.nodes:
                    self.gone.append(words[0])
                    return self._look_up(key, None)
                if (val := self.g.nodes[words[0]].limits.get(words[1])) is None:
                    raise Uncheckable(f"nodes.{words[0]}.limits.{words[1]} is not given")
                return self._look_up(key, parse_range(val, f"{words[0]}.{words[1]}"))
        raise Uncheckable(f"{type(node).__name__} is not allowed in a formula; see 'formulas' in board-graph-schema.md")

    def span(self) -> tuple[float, float]:
        """Lowest and highest result over every combination of the ends of all tolerances."""
        loose = [k for k, (lo, hi) in self.ranges.items() if lo != hi]
        if len(loose) > MAX_CORNERS:
            raise Uncheckable(f"more than {MAX_CORNERS} toleranced values; split it")
        fixed = {k: r[0] for k, r in self.ranges.items()}
        try:
            got = [self.run({**fixed, **{k: self.ranges[k][i] for k, i in zip(loose, ends)}}) for ends in itertools.product((0, 1), repeat=len(loose))]
        except (ArithmeticError, ValueError, TypeError) as exc:
            raise Uncheckable(f"cannot be calculated: {exc}") from exc
        if any(isinstance(x, complex) or not math.isfinite(x) for x in got):
            raise Uncheckable("gives no finite number")
        return min(got), max(got)


def check_formulas(g: BoardGraph, add) -> tuple[int, set[str]]:
    """Returns how many could be calculated, and the parts they use."""
    rows = g.spec.get("formulas") or []
    if not isinstance(rows, list):
        add("UNCHECKABLE", "board", "formula", "'formulas' must be a list")
        return 0, set()
    done, used = 0, set()
    for k, row in enumerate(rows):
        name = str(row.get("name") or f"formula {k + 1}") if isinstance(row, dict) else f"formula {k + 1}"
        try:
            if not isinstance(row, dict) or not isinstance(row.get("expr"), str):
                raise Uncheckable("needs 'expr'")
            if extra := sorted(set(row) - {"name", "expr", "min", "max", "unit", "source", "note"}):
                raise Uncheckable(f"unknown field(s): {', '.join(extra)}")
            low, high = (None if row.get(x) is None else float(row[x]) for x in ("min", "max"))
            if low is None and high is None:
                raise Uncheckable("needs 'min', 'max', or both")
            if any(x is not None and not math.isfinite(x) for x in (low, high)):
                raise Uncheckable("'min' and 'max' must be finite numbers")
            f = Formula(row["expr"], g)
            if f.gone:
                add("VIOLATION", name, "formula-part-gone", f"{row['expr']} needs {', '.join(sorted(set(f.gone)))}, which is not fitted or not in the netlist")
                continue
            lo, hi = f.span()
        except (Uncheckable, TypeError, ValueError) as exc:
            add("UNCHECKABLE", name, "formula", str(exc))
            continue
        done += 1
        used |= set(f.ranges)
        unit = f" {row['unit']}" if row.get("unit") else ""
        text = f"{row['expr']} = {lo:.4g} to {hi:.4g}{unit}, wanted " + (f"{low:g} to {high:g}" if None not in (low, high) else f"at least {low:g}" if high is None else f"at most {high:g}") + unit
        tiny = max(1e-9 * max(abs(lo), abs(hi)), 1e-15)  # rounding of the last digit is no violation
        if (low is not None and lo < low - tiny) or (high is not None and hi > high + tiny):
            add("VIOLATION", name, "formula", text)
        else:
            add("INFO", name, "formula-ok", text)
        if not str(row.get("source") or "").strip():
            add("MISSING", name, "formula-source", "has no 'source': which datasheet equation or note is this?")
    return done, used


def _feeds(g: BoardGraph, cn: ComponentNode) -> list[str]:
    return sorted({p.net for p in cn.pins.values() if p.kicad_type.startswith("power_in") and not g.is_gnd_net(p.net)})


def check_supplies(g: BoardGraph, add) -> tuple[int, int]:
    """Supply range of chips that no regulator block judges; returns how many were judged, and out of how many."""
    judged, blank = 0, []
    half = 0
    regulators = {str(b.get("ic")) for b in g.blocks if b.get("type") in ("buck", "boost", "buck_boost", "linear")}
    chips = [cn for _, cn in sorted(g.nodes.items()) if cn.is_a("(U|PS)") and cn.ref not in regulators]
    for cn in chips:
        feeds = [n for n in _feeds(g, cn) if g.nets[n].v_range]
        need = [(s, float(cn.limits[k])) for s, k in ((0, "vin_min"), (1, "vin_max")) if cn.limits.get(k) is not None]
        if not feeds and not need:
            continue
        if not need or len(feeds) != 1:
            blank.append(cn.ref + ("" if feeds else " (no power pin on a rail with a v_range)"))
            continue
        judged += 1
        if len(need) < 2:
            half += 1
            blank.append(f"{cn.ref} (no {'vin_max' if need[0][0] == 0 else 'vin_min'})")
        for side, limit in need:
            volts = g.nets[feeds[0]].v_range[side]
            if volts < limit - 1e-9 if side == 0 else volts > limit + 1e-9:
                add("VIOLATION", "board", "supply-range", f"{cn.ref} ({cn.value}) is fed from {g.sheet_short(feeds[0])}, which {'falls to' if side == 0 else 'reaches'} {volts:g} V; it works {'from' if side == 0 else 'up to'} {limit:g} V")
    for cn in chips:
        rails = {kind: g.nets[p.net].v_range for p in sorted(cn.pins.values(), key=lambda p: (g.nets[p.net].v_range or (0, 0))[1]) for kind, rx in (("analog", r"VDDA\d?|AVDD\d?|AVCC"), ("digital", r"VDD_?\d{0,2}|DVDD|VCC")) if re.fullmatch(rx, p.fn, re.I) and g.nets[p.net].v_range and not g.is_gnd_net(p.net)}
        if len(rails) == 2 and rails["analog"][0] < rails["digital"][1] - 0.3 and rails["analog"] != rails["digital"]:
            add("REVIEW", "board", "analog-supply-low", f"{cn.ref} ({cn.value}): its analogue supply can be {rails['analog'][0]:g} V while the digital one is {rails['digital'][1]:g} V; most controllers allow about 0.3 V between them")
    if blank:
        add("REVIEW", "board", "supply-not-judged", f"{len(blank)} chip(s) have no vin_min and vin_max, or several supplies, so nobody compared their supply with the datasheet: {', '.join(blank[:12])}" + (f" and {len(blank) - 12} more" if len(blank) > 12 else ""))
    return judged, judged + len(blank) - half


def _steady(g: BoardGraph, net: str) -> bool:
    """A rail that holds a pull-up: it has a range and never sits at 0 V, as a signal does."""
    return bool(g.nets[net].v_range) and g.nets[net].v_range[0] > 0.0


def _level(g: BoardGraph, net: str, own: str) -> str:
    """The rail a strap pin is tied to, directly or through one resistor; 'GND' for any ground. A net that a part other than `own` drives is no strap."""
    if g.is_gnd_net(net):
        return "GND"
    if _steady(g, net) or g.nets[net].is_supply or _i2c_role(short(net)):  # a bus line has a pull-up and is no strap
        return net
    if any(t.ref != own and not g.nodes[t.ref].is_a("R") and not g.nodes[t.ref].is_a("TP") and not g.nodes[t.ref].is_a("C") and t.kicad_type.startswith(("output", "bidirectional", "tri_state", "open_")) for t in g.nets[net].terminals):
        return net
    far = {n for t in g.nets[net].terminals if g.nodes[t.ref].is_a("R") for n in g.nodes[t.ref].other_nets(net)}
    return _level(g, next(iter(far)), own) if len(far) == 1 and (g.is_gnd_net(next(iter(far))) or _steady(g, next(iter(far))) or g.nets[next(iter(far))].is_supply) else net


def i2c_address(g: BoardGraph, cn: ComponentNode, rule: Any) -> int:
    """Address of a chip from nodes.<ref>.i2c_addr and the way its address pins are wired."""
    num = lambda x: int(str(x), 0)
    if not isinstance(rule, dict):
        return num(rule)
    if not isinstance(rule.get("map", {}), dict) or not isinstance(rule.get("pins", {}), dict) or set(rule) not in ({"pin", "map"}, {"base", "pins"}, {"base"}):
        raise Uncheckable('i2c_addr must be an address, {"base", "pins"}, or {"pin", "map"}')
    at = {name.upper(): p.net for p in cn.pins.values() for name in re.split(r"[/ ]", p.fn)} | {p.fn.upper(): p.net for p in cn.pins.values()} | {p.pin.upper(): p.net for p in cn.pins.values()}

    def wired(pin: str) -> str:
        if (net := at.get(str(pin).upper())) is None:
            raise Uncheckable(f"has no pin {pin}")
        return _level(g, net, cn.ref)

    def names(key: str, here: str) -> bool:
        if GROUND.match(key):
            return here == "GND"
        if key in ("SDA", "SCL"):
            return _i2c_role(short(here)) == key
        try:
            return here != "GND" and g.resolve_net(key) == here
        except Uncheckable:
            return False  # a rail that this board does not have

    if "map" in rule:
        here = wired(str(rule["pin"]))
        if (hit := next((addr for key, addr in rule["map"].items() if names(str(key), here)), None)) is None:
            raise Uncheckable(f"pin {rule['pin']} is on {short(here)}, which its map does not name")
        return num(hit)
    got = num(rule["base"])
    for pin, weight in (rule.get("pins") or {}).items():
        here = wired(pin)
        if here != "GND" and not (_steady(g, here) or g.nets[here].is_supply):
            raise Uncheckable(f"address pin {pin} is on {short(here)}, neither ground nor a supply")
        got += 0 if here == "GND" else num(weight)
    return got


def i2c_buses(g: BoardGraph) -> dict[str, list[str]]:
    """{SDA net: [chips that answer on it]}; a controller, whose pin is a port, asks and does not answer."""
    out = {}
    for name, nn in sorted(g.nets.items()):
        chips = sorted({t.ref for t in nn.terminals if g.nodes[t.ref].is_a("U") and _i2c_role(t.fn) == "SDA" and not any(PORT_PIN.fullmatch(re.split(r"[/ ]", p.fn)[0]) and p.net == name for p in g.nodes[t.ref].pins.values())})
        if len(chips) > 1:
            out[name] = chips
    return out


def check_i2c_addresses(g: BoardGraph, add) -> int:
    """Two chips with one address on the same bus."""
    done = 0
    for name, chips in i2c_buses(g).items():
        seen: dict[int, str] = {}
        blank = []
        for ref in chips:
            if (rule := g.nodes[ref].i2c_addr) is None:
                blank.append(ref)
                continue
            try:
                addr = i2c_address(g, g.nodes[ref], rule)
            except (Uncheckable, KeyError, TypeError, ValueError) as exc:
                add("UNCHECKABLE", "board", "i2c-address", f"{ref}: {exc}")
                continue
            done += 1
            if addr in seen:
                add("VIOLATION", "board", "i2c-address", f"{seen[addr]} and {ref} both answer to 0x{addr:02X} on {short(name)}")
            seen.setdefault(addr, ref)
        if blank:
            add("REVIEW", "board", "i2c-address-unknown", f"{', '.join(blank)} on {short(name)}: no i2c_addr, so nobody compared the addresses of this bus")
    return done


def _held(g: BoardGraph, net: str, pull: tuple[str, float] | None) -> tuple[set[str], tuple[float, float] | None]:
    """Nets joined to `net` through series resistors, and the level of `net` when only resistors hold it, with every rail at its lowest and at its highest; `pull` adds 25 kohm to a voltage on one net."""
    from bg_checks import _gauss_solve
    group, todo, links, ends = [net], [net], [], []
    while todo:
        here = todo.pop()
        for t in g.nets[here].terminals:
            cn = g.nodes[t.ref]
            if not cn.is_a("R") or (ohm := ohms(cn.value)) is None or not (far := cn.other_nets(here)):
                continue
            siemens = 1.0 / max(ohm, 1e-3)  # a 0 ohm link is a wire
            if g.is_gnd_net(far[0]):
                ends.append((here, siemens, (0.0, 0.0)))
            elif _steady(g, far[0]):
                ends.append((here, siemens, g.nets[far[0]].v_range))
            elif far[0] in group:
                links.append((here, far[0], siemens / 2.0))  # seen from both sides
            elif len(group) < 6 and not g.nets[far[0]].is_supply:
                group.append(far[0])
                todo.append(far[0])
                links.append((here, far[0], siemens / 2.0))
    if pull:
        ends.append((pull[0], 1.0 / 25e3, (pull[1], pull[1])))
    if not ends:
        return set(group), None
    n, out = len(group), []
    for side in (0, 1):
        a, b = [[0.0] * n for _ in range(n)], [0.0] * n
        for x, y, c in links:
            p, q = group.index(x), group.index(y)
            a[p][p] += c
            a[q][q] += c
            a[p][q] -= c
            a[q][p] -= c
        for x, c, volts in ends:
            a[group.index(x)][group.index(x)] += c
            b[group.index(x)] += c * volts[side]
        for k in range(n):
            a[k][k] += 1e-12  # a branch that leads nowhere follows its neighbour
        if (volts := _gauss_solve(a, b)) is None:
            return set(group), None
        out.append(volts[0])
    return set(group), (out[0], out[1])


def _wanted_level(g: BoardGraph, group: set[str], level: str, io: float) -> tuple[tuple[float, float], str]:
    """Highest 'low' or lowest 'high' that the receivers on the line accept, with the rails at their lowest and at their highest, and why."""
    from bg_checks import _logic_thresholds, _pin_spec_for
    twice = lambda x: (float(x), float(x))
    need = [(twice(min(0.8, 0.3 * io)), f"30 % of {io:g} V") if level == "low" else (twice(0.7 * io), f"70 % of {io:g} V")]
    for t in (t for n in group for t in g.nets[n].terminals):
        cn = g.nodes[t.ref]
        if cn.is_a("Q") and level == "high" and (m := re.fullmatch(r"(?:G|GATE)_?(\d?)", t.fn, re.I)) and (src := cn.pin_net(rf"(S|SOURCE)_?{m[1]}") or cn.pin_net(r"S\d?|SOURCE")) and _steady(g, src):
            need.append((tuple(v - 0.8 for v in g.nets[src].v_range), f"{t.ref} blocks only near its source, {g.sheet_short(src)}"))
        elif (fam := _logic_thresholds(g, _pin_spec_for(cn, t).get("logic"))) and not PORT_PIN.fullmatch(re.split(r"[/ ]", t.fn)[0]):
            need.append((twice(fam["vil_max" if level == "low" else "vih_min"]), f"logic levels of {t.ref}.{t.pin}"))
    given = need[1:]  # a level from a datasheet replaces the rule of thumb
    return (min if level == "low" else max)(given or need, key=lambda x: x[0])


def check_reset_state(g: BoardGraph, add) -> int:
    """nets.<name>.reset: the level a control line must have while the controller is in reset, and then while its boot ROM runs."""
    done = 0
    for raw, data in (g.spec.get("nets") or {}).items():
        want = data.get("reset") if isinstance(data, dict) else None
        if want is None:
            continue
        want = want if isinstance(want, dict) else {"level": want}
        try:
            net = g.resolve_net(raw)
            level, boot, by = want.get("level"), want.get("boot"), str(want.get("by") or "").strip()
            if level not in ("low", "high") or boot not in (None, "low", "high", "pull-up", "pull-down") or set(want) - {"level", "boot", "by"}:
                raise Uncheckable('reset must be "low", "high", or {"level": ..., "boot": "low|high|pull-up|pull-down", "by": "who holds it"}')
        except (Uncheckable, TypeError) as exc:
            add("UNCHECKABLE", "board", "reset-state", f"{raw}: {exc}")
            continue
        done += 1
        group, idle = _held(g, net, None)
        port, io = next(((n, _own_rail(g, g.nodes[t.ref])) for n in sorted(group, key=lambda n: n != net) for t in g.nets[n].terminals if PORT_PIN.fullmatch(re.split(r"[/ ]", t.fn)[0])), (net, None))
        if io is None:
            io = g.assume(f"{raw}:io-3v3", f"the controller that drives {raw} runs at 3.3 V (no rail with a v_range found at it)") or 3.3
        limits, why = _wanted_level(g, group, level, io)
        good = lambda at: all(v <= x + 1e-9 if level == "low" else v >= x - 1e-9 for v, x in zip(at, limits))  # a gate and its source move together
        bound = f"{limits[0]:.2f}" if limits[0] == limits[1] else f"{limits[0]:.2f} to {limits[1]:.2f}"
        say = f"{raw} must be {level} before the firmware runs"
        if idle is None:
            add("REVIEW" if by else "VIOLATION", "board", "reset-state", f"{raw} is held {level} by {by}, not by a resistor on the board" if by else f"{say}, and no resistor holds it there while the controller is in reset")
        elif not good(idle):
            add("VIOLATION", "board", "reset-state", f"{say} and its resistors put it at {idle[0]:.2f} to {idle[1]:.2f} V; {level} means {'at most' if level == 'low' else 'at least'} {bound} V ({why})")
        if boot in ("low", "high") and boot != level:
            add("VIOLATION", "board", "reset-state", f"{say}, and the boot ROM drives it {boot}: no resistor can hold it, use another pin")
        elif boot in ("pull-up", "pull-down"):
            at = _held(g, net, (port, io if boot == "pull-up" else 0.0))[1]
            if at and not good(at):
                add("VIOLATION", "board", "reset-state", f"{say} and sits at {at[0]:.2f} to {at[1]:.2f} V against the {boot} of the boot ROM (25 kohm); {level} means {'at most' if level == 'low' else 'at least'} {bound} V ({why})")
            elif at and idle and good(idle):
                add("INFO", "board", "reset-state-ok", f"{say} and sits at {at[0]:.2f} to {at[1]:.2f} V against the {boot} of the boot ROM")
        elif idle and good(idle):
            add("INFO", "board", "reset-state-ok", f"{say} and sits at {idle[0]:.2f} to {idle[1]:.2f} V")
    return done


ILIM_PIN = r"I_?LIM(IT)?\d?|I_?SET\d?|R_?LIM|OC_?SET"


def draft_design(g: BoardGraph) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """Blanks for a new graph file: nodes with supply limits and addresses, nets whose reset level matters, and resistors that set a limit."""
    nodes: dict[str, Any] = {ref: {"source": "", "limits": {"vin_min": None, "vin_max": None}, "pin_specs": {}} for ref, cn in sorted(g.nodes.items()) if cn.is_a("(U|PS)") and len(_feeds(g, cn)) == 1}
    for ref in sorted({r for chips in i2c_buses(g).values() for r in chips}):
        nodes.setdefault(ref, {"source": "", "limits": {}, "pin_specs": {}})["i2c_addr"] = None
    lines = sorted({net for rows in switching_pins(Netlist(str(g.netlist_path))).values() for _, net, _ in rows})
    setters = [(ref, t.ref) for ref, cn in sorted(g.nodes.items()) if cn.is_a("U") and (net := cn.pin_net(ILIM_PIN)) and not g.is_gnd_net(net) for t in g.nets[net].terminals if g.nodes[t.ref].is_a("R")]
    return nodes, lines, [{"name": f"{ref} current limit", "expr": r, "min": None, "max": None, "unit": "A", "source": ""} for ref, r in setters]


def check_loose_limits(g: BoardGraph, add, used: set[str]) -> None:
    """Limits that depend on a part nobody connected to them, and FETs whose gate limit is unknown."""
    placed: set[str] = set()
    for b in g.blocks:
        bridge = [str(r) for k in ("high", "low") for r in [b.get(k)] if r] + [str(r) for k in ("high_fets", "low_fets") for r in b.get(k) or []]
        if b.get("type") == "buck_boost":
            bridge += transistors(buck_boost_legs(g, b))
        refs = g.twins(b) if b.get("type") in ("series", "switch") else ([str(b["ic"])] if b.get("ic") and b.get("type") in ("buck", "boost", "buck_boost", "linear") else []) + bridge
        placed |= set(refs)
        for ref in (r for r in refs if r in g.nodes):
            cn = g.nodes[ref]
            if (net := cn.pin_net(ILIM_PIN)) and not g.is_gnd_net(net) and not cn.limits.get("i_max_from_r"):
                setters = [t.ref for t in g.nets[net].terminals if g.nodes[t.ref].is_a("R")]
                if free := [r for r in setters if r not in used]:
                    add("MISSING", b["name"], "limit-resistor", f"{free[0]} ({g.nodes[free[0]].value}) sets the current limit of {ref}, and the limit in the file is a typed number: give limits.i_max_from_r or a formula that uses {free[0]}")
            r_mohm, rds = g.raw_r_mohm.get(ref), cn.limits.get("rds_hot_mohm")
            if b["type"] == "series" and r_mohm and rds and not 0.95 * float(r_mohm) <= float(rds) <= 2.5 * float(r_mohm):
                add("MISSING", b["name"], "two-resistances", f"{ref} has r_mohm {float(r_mohm):g} and rds_hot_mohm {float(rds):g}, and heat makes the second 1 to 2.5 times the first: one is from another part. The larger one was used")
            gate = cn.pin_net(r"(G|GATE)_?\d?") if cn.is_a("Q") else None
            if gate and cn.limits.get("vgs_max") is None:
                add("MISSING", b["name"], "gate-limit", f"{ref} ({cn.value}): no vgs_max, so its gate voltage is not judged")
    if rest := [r for r, cn in sorted(g.nodes.items()) if r not in placed and cn.is_a("Q") and cn.pin_net(r"(G|GATE)_?\d?") and cn.limits.get("vgs_max") is None]:
        add("REVIEW", "board", "gate-limit-unknown", f"{len(rest)} FET(s) outside the power blocks have no vgs_max, so their gate voltage is not judged: {', '.join(rest[:12])}" + (f" and {len(rest) - 12} more" if len(rest) > 12 else ""))


def _own_rail(g: BoardGraph, cn: ComponentNode, analogue: bool = False) -> float | None:
    """Highest voltage of the supply that the signal pins of a chip belong to: the pin named for it, else the rail with most supply pins, else the lowest."""
    feeds = [p for p in cn.pins.values() if p.kicad_type.startswith("power_in") and g.nets[p.net].v_range and not g.is_gnd_net(p.net)]
    named = [p for p in feeds if re.match(r"AVDD|VDDA|AVCC|VCCA|VA\b" if analogue else r"VDD_?IO|VIO|IOVDD|DVDD|VCC_?IO", p.fn, re.I)]
    count = Counter(p.net for p in named or feeds)
    return g.nets[max(count, key=lambda n: (count[n], -g.nets[n].v_range[1]))].v_range[1] if count else None


def check_measuring_pins(g: BoardGraph, add) -> None:
    """Controller and converter inputs that the circuit takes above the supply of the chip or below ground."""
    corners = (getattr(g, "solution", None) or {}).get("corners") or {}
    for ref, cn in sorted(g.nodes.items()):
        if not cn.is_a("U"):
            continue
        for p in cn.pins.values():
            first = re.split(r"[/ ]", p.fn)[0]
            if (rail := _own_rail(g, cn, analogue=not PORT_PIN.fullmatch(first))) is None:
                break
            if not (PORT_PIN.fullmatch(first) or re.fullmatch(r"A?IN\d*[PN+-]|AIN\d*|AN\d+|CH\d+|ADC\d?(_?(IN|CH)?\d*)", first, re.I)) or p.fn in cn.pin_specs or p.pin in cn.pin_specs or g.is_gnd_net(p.net):
                continue
            seen = list(g.nets[p.net].v_range or ()) + [c["mna_volts"][p.net] for c in corners.values() if p.net in c["mna_volts"]]
            if seen and max(seen) > rail + 0.3:
                add("VIOLATION", "board", "pin-above-supply", f"{ref}.{p.pin} ({p.fn}) on {g.sheet_short(p.net)} is taken to {max(seen):.2f} V, above its {rail:g} V supply: a reading is clipped and current flows through its protection diode. If the pin is made for it, say so in pin_specs")
            elif seen and min(seen) < -0.3:
                add("VIOLATION", "board", "pin-above-supply", f"{ref}.{p.pin} ({p.fn}) on {g.sheet_short(p.net)} is taken to {min(seen):.2f} V, below ground")


def check_line_diodes(g: BoardGraph, add) -> None:
    """Diodes that no block calculates: one that shorts a driven net to ground, and protection diodes too low for their line."""
    leds = {str(r) for b in g.blocks if b.get("type") == "led" for r in b.get("parts") or []}
    clamps = {str(r) for b in g.blocks if b.get("type") == "clamp" for r in [b.get("part")]}
    for ref, cn in sorted(g.nodes.items()):
        if not cn.is_a("D"):
            continue
        about = f"{cn.value} {cn.about} {cn.footprint} {cn.sym}"
        blocks_both_ways = cn.limits.get("vrwm") is not None or TVS.match(cn.value) or re.search(r"TVS|BIDIR|ESD", about, re.I)  # reversed one-way types are found by tvs-reversed
        light = ref in leds or re.search(r"(?<![A-Za-z])(LEDs?|green|red|yellow|blue|white)(?![A-Za-z])", about, re.I)
        anode, cathode = cn.pin_net(r"A|ANODE"), cn.pin_net(r"K|CATHODE")
        if anode and cathode and g.is_gnd_net(cathode) and not g.is_gnd_net(anode) and g.nets[anode].v_range and (top := g.nets[anode].v_range[1]) > 2.0 and not light and not blocks_both_ways:
            add("VIOLATION", "board", "diode-to-ground", f"{ref} ({cn.value}) has its anode on {g.sheet_short(anode)}, which reaches {top:g} V, and its cathode on ground: it conducts as soon as that net is driven")
        if ref in clamps or cn.limits.get("vrwm") is None:
            continue
        for net in sorted({p.net for p in cn.pins.values() if not g.is_gnd_net(p.net)}):
            span = g.nets[net].v_range
            if span is None:
                add("MISSING", "board", "line-clamp", f"{ref} ({cn.value}) protects {g.sheet_short(net)}, whose voltage is not given: nets.{g.sheet_short(net)}.v_range, with the common-mode range on a bus")
            elif (top := max(abs(span[0]), abs(span[1]))) > float(cn.limits["vrwm"]):
                add("VIOLATION", "board", "line-clamp", f"{ref} ({cn.value}) stands off {float(cn.limits['vrwm']):g} V on {g.sheet_short(net)}, which goes to {top:g} V in normal use: it clamps the signal")


INDUCTIVE_NAME = re.compile(r"(?<![a-z])(?:v_?)?(pumps?|pompa|pmp|motors?|mot|relays?|rly|solenoids?|sol|valves?|injectors?|clutch|contactor|horn|fans?|coil)(?![a-z])", re.I)


def _clamps(cn: ComponentNode) -> bool:
    """A part made to break down at a stated voltage."""
    return bool(cn.limits.get("vrwm") or cn.limits.get("vz_v") or TVS.match(cn.value) or zener_volts(cn) or re.search(r"\bTVS\b|zener|D_TVS|1N(4[67]|53)\d\d|BZ[A-Z]\d{2}|SMAZ|1\.5KE|SM15T|SM6T|P6KE", f"{cn.value} {cn.about} {cn.sym}", re.I))


def _pole(names: set[str], all_names: set[str]) -> str | None:
    """Which end of a diode sits on a net: 'A', 'K', 'COM' (the middle of a pair), '' for a pin without a function, None when the names tell nothing.

    A name that nobody knows gives None, so that the answer is a question and never a violation."""
    plain = lambda n: "COM" if re.fullmatch(r"(A_?\d?[/_]?[KC]|[KC]_?\d?[/_]?A)_?\d?", n, re.I) else re.sub(r"_?\d+$", "", n.upper())
    has_k = any(plain(n) in ("K", "CATHODE") for n in all_names)
    known = {"A": "A", "ANODE": "A", "K": "K", "CATHODE": "K", "CC": "K", "AA": "A", "COM": "COM", "C": "COM" if has_k else "K", **({"COMMON": "COM"} if has_k else {})}
    poles = {known.get(plain(n)) for n in names if not re.fullmatch(r"~?|NC_?\d*|N/C|DNC|EP|E?PAD|TAB|SH(IE)?LD|MP", n, re.I)}
    if not poles:
        return "" if names - {"", "~"} else None
    return poles.pop() if len(poles) == 1 else None


def _diode_paths(g: BoardGraph, net: str, goal, used: tuple[str, ...] = ()) -> list[tuple[str, list[tuple[str, bool | str | None, bool]]]]:
    """Ways from `net` over one or two diodes to a net that `goal` accepts: (that net, [(part, its cathode points to `net`, it is a clamp)]); "both" for a clamp that works both ways, None where the pins do not tell."""
    out = []
    for ref in dict.fromkeys(t.ref for t in g.nets[net].terminals):
        cn = g.nodes[ref]
        if ref in used or cn.is_a("(Q|R|C|L|J)") or not (cn.is_a("(D|CR|ZD|TVS)") or _clamps(cn) or re.search(r"schottky|rectifier|(freewheel|flyback)(ing)? diode", f"{cn.value} {cn.about}", re.I)):
            continue
        names = lambda n: {p.fn for p in cn.pins.values() if p.net == n}
        every = {p.fn for p in cn.pins.values()}
        two_way = _clamps(cn) and (re.search(r"bidir", f"{cn.about} {cn.sym}", re.I) or re.search(r"(SMAJ|SMBJ|SMCJ|SMDJ|P6SMB|P4SMA|SMF|1\.5KE|P6KE|SM15T|SM6T)\d+(\.\d+)?CA?Y?(?![A-Z])", cn.value, re.I) or all(re.fullmatch(r"A_?\d", n, re.I) for n in every))
        for far in dict.fromkeys(cn.other_nets(net)):
            here, there = _pole(names(net), every), _pole(names(far), every)
            way: bool | str | None
            if "" in (here, there):
                continue  # a pin without a function
            if two_way:
                way = "both"
            elif here == there and here is not None:
                continue  # from anode to anode of a pair: two diodes against each other
            elif {"A1", "A2", "K1", "K2"} <= {n.upper() for n in every} and not {n[-1:] for n in names(net)} & {n[-1:] for n in names(far)}:
                continue  # two separate diodes in one package
            else:
                way = None if None in (here, there) else here == "K" or there == "A"
            step = (ref, way, _clamps(cn))
            if goal(far):
                out.append((far, [step]))
            elif not used:
                out += [(stop, [step, *rest]) for stop, rest in _diode_paths(g, far, goal, (ref,))]
    return out


def _freewheel(g: BoardGraph, nets: list[str], rail: str, low: bool) -> tuple[str, str]:
    """(what the best path does, its parts): 'ok', 'high' (only above a clamping voltage), 'unknown' direction, 'reversed' (a short), or '' for none."""
    found: dict[str, str] = {}
    for net in nets:
        for stop, path in _diode_paths(g, net, lambda n: g.is_gnd_net(n) or (low and n == rail)):
            to_rail = not g.is_gnd_net(stop)
            free = lambda inward: all(way is inward for _, way, _ in path)  # inward: from `stop` to `net`, without any breakdown
            above = lambda inward: all(way is inward or (clamp and way is not None) for _, way, clamp in path)
            # Off, a coil pushes current out of a drain, and pulls it into a net that was fed from above
            if free(to_rail):  # the supply of the coil finds the same way while nothing should conduct
                kind = "reversed"
            elif free(not low):
                kind = "ok"
            elif above(not low):
                kind = "ok" if low else "high"
            else:
                kind = "unknown" if all(way in (None, not low) or clamp for _, way, clamp in path) else ""
            found.setdefault(kind, " + ".join(r for r, _, _ in path))
    return next(((k, found[k]) for k in ("reversed", "ok", "high", "unknown") if k in found), ("", ""))


def check_inductive_loads(g: BoardGraph, add) -> None:
    """A coil that a switch turns off needs a way for its current; without one the switch takes the voltage."""
    def net_of(b: dict[str, Any], key: str) -> str | None:
        try:
            return g.resolve_net(str(b[key])) if b.get(key) else None
        except Uncheckable:
            return None  # a wrong name is reported in C1

    parts = [b for b in g.blocks if b.get("type") in ("switch", "series") and g.nodes.get(str(b.get("part")))]
    makers = {n: b for b in parts if not b.get("low_side") and (n := net_of(b, "out"))}
    drain = lambda b: net_of(b, "out") or g.nodes[str(b["part"])].pin_net(r"D\d?|DRAIN|C|OUT\d?")
    sinks = {n: b for b in parts if b.get("type") == "switch" and b.get("low_side") and (n := drain(b))}
    chip = lambda b: g.nodes[str(b["part"])].is_a("U")
    flows = (getattr(g, "solution", None) or {}).get("amps_peak") or {}
    for b in g.blocks:
        if b.get("type") not in ("load", "switch") or b.get("inductive") is False:
            continue
        said, low = bool(b.get("inductive")), b.get("type") == "switch" and bool(b.get("low_side"))
        rail = net_of(b, "in") or ("" if said and low else None)
        if rail is None or (b["type"] == "switch" and not (said and g.nodes.get(str(b.get("part"))))):
            continue  # without the word of the designer, netlist_rules asks about transistors to ground
        if b["type"] == "load" and rail in sinks:  # the load is drawn at the drain
            low, switch, net, rail = True, sinks[rail], rail, net_of(sinks[rail], "in") or ""
            nets = behind_shunt(g, net)
        elif low:
            switch, net = b, drain(b)
            nets = behind_shunt(g, net) if net else []
        else:
            net = net_of(b, "out") if b["type"] == "switch" else rail
            if not net:
                continue
            switch, nets, walked = (b if b["type"] == "switch" else makers.get(net)), behind_shunt(g, net), {net}
            while switch and switch["type"] == "series" and not chip(switch):  # a fuse or shunt between switch and load
                up = net_of(switch, "in")
                if not up or up in walked:
                    switch = None
                    break
                walked.add(up)
                nets, switch = [*nets, *behind_shunt(g, up)], makers.get(up)
        if said and low and not net:
            add("REVIEW", b["name"], "freewheel-not-judged", f"no pin of {switch['part']} is called drain or output; name the net of the load as 'out' in its switch block")
            continue
        if low and not rail:
            add("REVIEW", b["name"], "freewheel-not-judged", f"the switch block of {switch['part']} names no supply ('in'), so the way of the coil current from {g.sheet_short(net)} was not looked at")
            continue
        if said and net and not switch:
            add("REVIEW", b["name"], "freewheel-not-judged", f"no switch block turns {g.sheet_short(net)} off, so the way of the coil current was not looked at; for a switch to ground, write inductive: true into the switch block")
        if not net or not switch or switch.get("active_clamp"):
            continue  # nothing on this board turns it off, or the switch has its own clamp
        leaves = any(g.nodes[t.ref].is_a("(J|P|CN|CON|X|TB)") for n in behind_shunt(g, net) for t in g.nets[n].terminals)
        hint = INDUCTIVE_NAME.search(f"{b['name']} {g.sheet_short(net)}".replace("_", " ")) if leaves and not said else None
        if not (said or hint):
            continue
        varistor = any(g.nodes[t.ref].is_a("(RV|MOV)") and not re.search(r"pot|trim", f"{g.nodes[t.ref].value} {g.nodes[t.ref].about} {g.nodes[t.ref].sym}", re.I) for n in nets for t in g.nets[n].terminals)
        kind, names = _freewheel(g, nets, rail, low)
        where, ref = g.sheet_short(net), str(switch["part"])
        amps = max(float(flows.get(net) or 0.0) if not low else 0.0, *(float(x.get(k) or 0.0) for x in g.blocks if x is b or (not low and x.get("type") == "load" and net_of(x, "in") == net) for k in ("peak_a", "current_a")))
        weak = [f"{r} ({v:g} A)" for r in names.split(" + ") if r and (v := float(g.nodes[r].limits.get("i_peak_max_a") or g.nodes[r].limits.get("i_max_a") or 0.0)) and v < amps]
        if varistor and kind != "reversed":
            continue
        if not kind:
            add("VIOLATION" if said and not chip(switch) else "REVIEW", b["name"], "freewheel-missing",
                f"{where} " + ("feeds an inductive load" if said else f"looks like the feed of an inductive load ('{hint[1]}')") + f", and no diode takes its current when {ref} switches off: "
                + (f"the drain rises until {ref} breaks down" if low else f"the net is pulled far below ground, and {ref} sees that on top of its supply; a capacitor only helps when it stores more than the coil")
                + ("" if said else ". Say inductive: true or false in this block (a fan with its own driver is false)") + ("; if the chip has its own clamp, say active_clamp: true in its block" if chip(switch) else ""))
        elif kind == "reversed":
            add("VIOLATION", b["name"], "freewheel-reversed", f"{names} is the wrong way round on {where}: it carries the full supply current, past the load or past {ref}")
        elif kind == "high":
            add("REVIEW", b["name"], "freewheel-high", f"{names} takes the current only above its breakdown voltage: when {ref} switches off, {where} goes that far below ground, and {ref} sees it on top of its supply. A diode or a one-way clamp holds it at -1 V")
        elif kind == "unknown":
            add("REVIEW", b["name"], "freewheel-unknown", f"{names} may take the current of {where} when {ref} switches off; its pin names do not tell its direction")
        elif weak:
            add("REVIEW", b["name"], "freewheel-weak", f"{names} takes the {amps:.3g} A of {where} when {ref} switches off, more than {', '.join(weak)}; compare the pulse with its surge rating and give i_peak_max_a")
        else:
            add("INFO", b["name"], "freewheel-ok", f"{names} takes the {amps:.3g} A of {where} when {ref} switches off")


def check_c8_design(g: BoardGraph, target_block: str | None = None) -> CheckSummary:
    """Whole-board questions; with --block only the limits of that block are looked at."""
    from board_graph import Finding, _summarize
    findings: list[Finding] = []
    names = {b.get("name") for b in g.blocks}
    add = lambda lv, sc, rule, txt: findings.append(Finding("c8_design", lv, sc, rule, txt)) if target_block in (None, sc) or (sc not in names and target_block is None) else None
    formulas, used = check_formulas(g, add)
    judged, chips = check_supplies(g, add)
    buses = check_i2c_addresses(g, add)
    resets = check_reset_state(g, add)
    check_loose_limits(g, add, used)
    check_measuring_pins(g, add)
    check_line_diodes(g, add)
    check_inductive_loads(g, add)
    if not g.spec.get("formulas"):
        add("REVIEW", "board", "no-formulas", "no hand calculation is stored: thresholds, current loops, timing, and limits set by a resistor are not repeated when a part changes (see 'formulas' in board-graph-schema.md)")
    return _summarize("c8_design", "C8 Designer's Formulas, Supplies, Addresses & Reset Levels", findings, f"formulas={formulas}, supplies judged={judged} of {chips}, i2c addresses={buses}, reset levels={resets}")
