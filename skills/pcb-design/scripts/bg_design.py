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

from netlist_rules import GROUND, PORT_PIN, Netlist, Uncheckable, _i2c_role, ohms, short, switching_pins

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
    if not cn.is_a("D"):
        return None
    if cn.limits.get("vz_v"):
        return float(cn.limits["vz_v"])
    m = re.search(r"(?:BZ[A-Z]\d{2}|BZ[A-Z]{2}\d{2}|MM[A-Z]*Z|DDZ)[-_]?[BC]?(\d{1,2})(?:V(\d))?(?!\d)", cn.value.upper().replace(" ", ""))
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
        tiny = 1e-9 * max(abs(lo), abs(hi))  # rounding of the last digit is no violation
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
    """Supply range of chips that no regulator block judges."""
    judged, blank = 0, []
    regulators = {str(b.get("ic")) for b in g.blocks if b.get("type") in ("buck", "boost", "linear")}
    chips = [cn for _, cn in sorted(g.nodes.items()) if re.match(r"(U|IC|PS)\d", cn.ref) and cn.ref not in regulators]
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
            blank.append(f"{cn.ref} (no {'vin_max' if need[0][0] == 0 else 'vin_min'})")
        for side, limit in need:
            volts = g.nets[feeds[0]].v_range[side]
            if volts < limit - 1e-9 if side == 0 else volts > limit + 1e-9:
                add("VIOLATION", "board", "supply-range", f"{cn.ref} ({cn.value}) is fed from {g.sheet_short(feeds[0])}, which {'falls to' if side == 0 else 'reaches'} {volts:g} V; it works {'from' if side == 0 else 'up to'} {limit:g} V")
    if blank:
        add("REVIEW", "board", "supply-not-judged", f"{len(blank)} chip(s) have no vin_min and vin_max, or several supplies, so nobody compared their supply with the datasheet: {', '.join(blank[:12])}" + (f" and {len(blank) - 12} more" if len(blank) > 12 else ""))
    return judged, len(blank)


def _steady(g: BoardGraph, net: str) -> bool:
    """A rail that holds a pull-up: it has a range and never sits at 0 V, as a signal does."""
    return bool(g.nets[net].v_range) and g.nets[net].v_range[0] > 0.0


def _level(g: BoardGraph, net: str) -> str:
    """The rail a strap pin is tied to, directly or through one resistor; 'GND' for any ground. A net that something else drives is no strap."""
    if g.is_gnd_net(net):
        return "GND"
    if _steady(g, net) or g.nets[net].is_supply:
        return net
    if any(not g.nodes[t.ref].is_a("R") and not g.nodes[t.ref].is_a("TP") and not g.nodes[t.ref].is_a("C") and t.kicad_type.startswith(("output", "bidirectional", "tri_state", "open_")) for t in g.nets[net].terminals):
        return net
    far = {n for t in g.nets[net].terminals if g.nodes[t.ref].is_a("R") for n in g.nodes[t.ref].other_nets(net)}
    return _level(g, next(iter(far))) if len(far) == 1 and (g.is_gnd_net(next(iter(far))) or _steady(g, next(iter(far)))) else net


def i2c_address(g: BoardGraph, cn: ComponentNode, rule: Any) -> int:
    """Address of a chip from nodes.<ref>.i2c_addr and the way its address pins are wired."""
    num = lambda x: int(str(x), 0)
    if not isinstance(rule, dict):
        return num(rule)
    if set(rule) not in ({"pin", "map"}, {"base", "pins"}, {"base"}):
        raise Uncheckable('i2c_addr must be an address, {"base", "pins"}, or {"pin", "map"}')
    at = {name.upper(): p.net for p in cn.pins.values() for name in re.split(r"[/ ]", p.fn)} | {p.fn.upper(): p.net for p in cn.pins.values()} | {p.pin: p.net for p in cn.pins.values()}

    def wired(pin: str) -> str:
        if (net := at.get(str(pin).upper())) is None:
            raise Uncheckable(f"has no pin {pin}")
        return _level(g, net)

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
    """Nets joined to `net` through series resistors, and the level of `net` when only resistors hold it; `pull` adds 25 kohm to a voltage on one net."""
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
    return set(group), (min(out), max(out))


def _wanted_level(g: BoardGraph, group: set[str], net: str, level: str, io: float) -> tuple[float, str]:
    """Highest 'low' or lowest 'high' that the receivers on the line accept, and why."""
    from bg_checks import _logic_thresholds, _pin_spec_for
    need = [(min(0.8, 0.3 * io), f"30 % of {io:g} V") if level == "low" else (0.7 * io, f"70 % of {io:g} V")]
    for t in (t for n in group for t in g.nets[n].terminals):
        cn = g.nodes[t.ref]
        if cn.is_a("Q") and level == "high" and re.fullmatch(r"(G|GATE)_?\d?", t.fn, re.I) and (src := cn.pin_net(r"S\d?|SOURCE")) and _steady(g, src):
            need.append((g.nets[src].v_range[1] - 0.8, f"{t.ref} blocks only near its source, {g.sheet_short(src)}"))
        elif (fam := _logic_thresholds(g, _pin_spec_for(cn, t).get("logic"))) and not PORT_PIN.fullmatch(re.split(r"[/ ]", t.fn)[0]):
            need.append((float(fam["vil_max" if level == "low" else "vih_min"]), f"logic levels of {t.ref}.{t.pin}"))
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
        limit, why = _wanted_level(g, group, net, level, io)
        good = lambda at: at[1] <= limit if level == "low" else at[0] >= limit
        say = f"{raw} must be {level} before the firmware runs"
        if idle is None:
            add("REVIEW" if by else "VIOLATION", "board", "reset-state", f"{raw} is held {level} by {by}, not by a resistor on the board" if by else f"{say}, and no resistor holds it there while the controller is in reset")
        elif not good(idle):
            add("VIOLATION", "board", "reset-state", f"{say} and its resistors put it at {idle[0]:.2f} to {idle[1]:.2f} V; {level} means {'at most' if level == 'low' else 'at least'} {limit:.2f} V ({why})")
        if boot in ("low", "high") and boot != level:
            add("VIOLATION", "board", "reset-state", f"{say}, and the boot ROM drives it {boot}: no resistor can hold it, use another pin")
        elif boot in ("pull-up", "pull-down"):
            at = _held(g, net, (port, io if boot == "pull-up" else 0.0))[1]
            if at and not good(at):
                add("VIOLATION", "board", "reset-state", f"{say} and sits at {at[0]:.2f} to {at[1]:.2f} V against the {boot} of the boot ROM (25 kohm); {level} means {'at most' if level == 'low' else 'at least'} {limit:.2f} V ({why})")
            elif at and idle and good(idle):
                add("INFO", "board", "reset-state-ok", f"{say} and sits at {at[0]:.2f} to {at[1]:.2f} V against the {boot} of the boot ROM")
        elif idle and good(idle):
            add("INFO", "board", "reset-state-ok", f"{say} and sits at {idle[0]:.2f} to {idle[1]:.2f} V")
    return done


ILIM_PIN = r"I_?LIM(IT)?\d?|I_?SET\d?|R_?LIM|OC_?SET"


def draft_design(g: BoardGraph) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """Blanks for a new graph file: nodes with supply limits and addresses, nets whose reset level matters, and resistors that set a limit."""
    nodes: dict[str, Any] = {ref: {"source": "", "limits": {"vin_min": None, "vin_max": None}, "pin_specs": {}} for ref, cn in sorted(g.nodes.items()) if re.match(r"(U|IC|PS)\d", ref) and len(_feeds(g, cn)) == 1}
    for ref in sorted({r for chips in i2c_buses(g).values() for r in chips}):
        nodes.setdefault(ref, {"source": "", "limits": {}, "pin_specs": {}})["i2c_addr"] = None
    lines = sorted({net for rows in switching_pins(Netlist(str(g.netlist_path))).values() for _, net, _ in rows})
    setters = [(ref, t.ref) for ref, cn in sorted(g.nodes.items()) if cn.is_a("U") and (net := cn.pin_net(ILIM_PIN)) and not g.is_gnd_net(net) for t in g.nets[net].terminals if g.nodes[t.ref].is_a("R")]
    return nodes, lines, [{"name": f"{ref} current limit", "expr": r, "min": None, "max": None, "unit": "A", "source": ""} for ref, r in setters]


def check_loose_limits(g: BoardGraph, add, used: set[str]) -> None:
    """Limits that depend on a part nobody connected to them, and FETs whose gate limit is unknown."""
    for b in g.blocks:
        bridge = [str(r) for k in ("high", "low") for r in [b.get(k)] if r] + [str(r) for k in ("high_fets", "low_fets") for r in b.get(k) or []]
        refs = g.twins(b) if b.get("type") in ("series", "switch") else [str(b.get("ic"))] if b.get("type") in ("buck", "boost", "linear") else bridge
        for ref in (r for r in refs if r in g.nodes):
            cn = g.nodes[ref]
            if (net := cn.pin_net(ILIM_PIN)) and not g.is_gnd_net(net) and not cn.limits.get("i_max_from_r"):
                setters = [t.ref for t in g.nets[net].terminals if g.nodes[t.ref].is_a("R")]
                if free := [r for r in setters if r not in used]:
                    add("MISSING", b["name"], "limit-resistor", f"{free[0]} ({g.nodes[free[0]].value}) sets the current limit of {ref}, and the limit in the file is a typed number: give limits.i_max_from_r or a formula that uses {free[0]}")
            r_mohm, rds = g.raw_r_mohm.get(ref), cn.limits.get("rds_hot_mohm")
            if b["type"] == "series" and r_mohm and rds and not float(r_mohm) <= 1.05 * float(rds) <= 1.05 * 1.6 * float(r_mohm):
                add("MISSING", b["name"], "two-resistances", f"{ref} has r_mohm {float(r_mohm):g} and rds_hot_mohm {float(rds):g}, and heat makes the second 1.0 to 1.6 times the first: one is from another part. The larger one was used")
            gate = cn.pin_net(r"(G|GATE)_?\d?") if cn.is_a("Q") else None
            if gate and cn.limits.get("vgs_max") is None:
                add("MISSING", b["name"], "gate-limit", f"{ref} ({cn.value}): no vgs_max, so its gate voltage is not judged")


def _own_rail(g: BoardGraph, cn: ComponentNode) -> float | None:
    """Highest voltage of the rail that most supply pins of a chip are on: its I/O supply, not a VBUS or backup pin."""
    count = Counter(p.net for p in cn.pins.values() if p.kicad_type.startswith("power_in") and g.nets[p.net].v_range and not g.is_gnd_net(p.net))
    return g.nets[max(count, key=lambda n: (count[n], g.nets[n].v_range[1]))].v_range[1] if count else None


def check_measuring_pins(g: BoardGraph, add) -> None:
    """Controller and converter inputs that the circuit takes above the supply of the chip or below ground."""
    corners = (getattr(g, "solution", None) or {}).get("corners") or {}
    for ref, cn in sorted(g.nodes.items()):
        if not re.match(r"(U|IC)\d", ref) or (rail := _own_rail(g, cn)) is None:
            continue
        for p in cn.pins.values():
            first = re.split(r"[/ ]", p.fn)[0]
            if not (PORT_PIN.fullmatch(first) or re.fullmatch(r"A?IN\d*[PN+-]|AIN\d*|AN\d+|CH\d+|ADC\d?(_?(IN|CH)?\d*)", first, re.I)) or p.fn in cn.pin_specs or p.pin in cn.pin_specs or g.is_gnd_net(p.net):
                continue
            seen = list(g.nets[p.net].v_range or ()) + [c["mna_volts"][p.net] for c in corners.values() if p.net in c["mna_volts"]]
            if seen and max(seen) > rail + 0.3:
                add("VIOLATION", "board", "pin-above-supply", f"{ref}.{p.pin} ({p.fn}) on {g.sheet_short(p.net)} is taken to {max(seen):.2f} V, above its {rail:g} V supply: a reading is clipped and current flows through its protection diode. If the pin is made for it, say so in pin_specs")
            elif seen and min(seen) < -0.3:
                add("VIOLATION", "board", "pin-above-supply", f"{ref}.{p.pin} ({p.fn}) on {g.sheet_short(p.net)} is taken to {min(seen):.2f} V, below ground")


def check_c8_design(g: BoardGraph, target_block: str | None = None) -> CheckSummary:
    """Whole-board questions; with --block only the limits of that block are looked at."""
    from board_graph import Finding, _summarize
    findings: list[Finding] = []
    names = {b.get("name") for b in g.blocks}
    add = lambda lv, sc, rule, txt: findings.append(Finding("c8_design", lv, sc, rule, txt)) if target_block in (None, sc) or (sc not in names and target_block is None) else None
    formulas, used = check_formulas(g, add)
    judged, blank = check_supplies(g, add)
    buses = check_i2c_addresses(g, add)
    resets = check_reset_state(g, add)
    check_loose_limits(g, add, used)
    check_measuring_pins(g, add)
    if not g.spec.get("formulas"):
        add("REVIEW", "board", "no-formulas", "no hand calculation is stored: thresholds, current loops, timing, and limits set by a resistor are not repeated when a part changes (see 'formulas' in board-graph-schema.md)")
    return _summarize("c8_design", "C8 Designer's Formulas, Supplies, Addresses & Reset Levels", findings, f"formulas={formulas}, supplies judged={judged} of {judged + blank}, i2c addresses={buses}, reset levels={resets}")
