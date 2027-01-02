#!/usr/bin/env python3
"""Checks C5 (Dynamics & Independent SPICE Cross-Verification) and C6 (Coupled Electro-Thermal) for board_graph.py.

Stdlib only; uses KiCad's embedded libngspice shared library (or system libngspice) via ctypes when available.
Never silently passes if SPICE is unavailable (returns UNCHECKABLE unless explicitly opted out).
"""
from __future__ import annotations

import ctypes
import functools
import glob
import math
import os
import re
import sys
import threading
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bg_buckboost import COIL_TYPES, behind_shunt, buck_boost_dynamics, buck_boost_legs, transistors
from bg_checks import NO_DRAW, _block_v_range, _boost_loss_w, _node_limits, is_sink, led_amps, solve_power_network
from netlist_rules import Uncheckable, is_ground, ohms, short

if TYPE_CHECKING:
    from board_graph import BoardGraph, CheckSummary


# ---------------------------------------------------------------------------
# Embedded libngspice bridge (cross-platform discovery, zero pip dependencies)
# ---------------------------------------------------------------------------

class _NgVecInfo(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("type", ctypes.c_int),
        ("flags", ctypes.c_short),
        ("real", ctypes.POINTER(ctypes.c_double)),
        ("comp", ctypes.c_void_p),
        ("n", ctypes.c_int),
    ]


class _NgComplex(ctypes.Structure):
    _fields_ = [("real", ctypes.c_double), ("imag", ctypes.c_double)]


_NG_LIB: Any = None
_NG_CBS: Any = None
_NG_LOG: list[str] = []


def find_libngspice() -> str | None:
    """Locate libngspice shared library (env override, KiCad bundle, or system paths)."""
    if "LIBNGSPICE_PATH" in os.environ:
        env = os.environ["LIBNGSPICE_PATH"].strip()
        if not env or env.lower() == "none":
            return None
        return env if Path(env).is_file() else None
    candidates: list[str] = []
    if sys.platform == "darwin":
        candidates += [
            "/Applications/KiCad/KiCad.app/Contents/PlugIns/sim/libngspice.dylib",
            "/opt/homebrew/lib/libngspice.dylib",
            "/usr/local/lib/libngspice.dylib",
        ]
    elif sys.platform.startswith("linux"):
        bases = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p]
        bases += [
            "/usr/lib/x86_64-linux-gnu",
            "/usr/lib/aarch64-linux-gnu",
            "/usr/lib64",
            "/usr/lib",
            "/usr/local/lib",
            "/usr/local/lib64",
        ]
        for base in bases:
            candidates += sorted(glob.glob(f"{base}/libngspice.so*"))
        candidates += sorted(glob.glob("/usr/lib/kicad*/libngspice.so*"))
    elif sys.platform == "win32":
        candidates += glob.glob(r"C:\Program Files\KiCad\*\bin\ngspice*.dll")
        candidates += glob.glob(r"C:\Program Files\KiCad\*\bin\libngspice*.dll")
    for p in candidates:
        if Path(p).is_file():
            return p
    return None


_NG_LOCK = threading.Lock()


def _init_ngspice() -> Any:
    global _NG_LIB, _NG_CBS
    if _NG_LIB is not None:
        return _NG_LIB
    lib_path = find_libngspice()
    if not lib_path:
        return None
    os.environ.setdefault("SPICE_SCRIPTS", "")
    lib = ctypes.CDLL(lib_path)
    cb_str = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
    cb_stat = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
    cb_exit = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_bool, ctypes.c_bool, ctypes.c_int, ctypes.c_void_p)
    _NG_CBS = (
        cb_str(lambda s, i, u: _NG_LOG.append(s.decode("utf-8", "replace")) or 0),
        cb_stat(lambda s, i, u: 0),
        cb_exit(lambda *a: 0),
    )
    lib.ngSpice_Init(_NG_CBS[0], _NG_CBS[1], _NG_CBS[2], None, None, None, None)
    lib.ngGet_Vec_Info.restype = ctypes.POINTER(_NgVecInfo)
    lib.ngSpice_Command.argtypes = [ctypes.c_char_p]
    _NG_LIB = lib
    return lib


def _one_at_a_time(run: Any) -> Any:
    """ngspice keeps its circuit in global memory: a second call while one is running crashes the process."""
    @functools.wraps(run)
    def locked(*args: Any) -> Any:
        with _NG_LOCK:
            return run(*args)
    return locked


@_one_at_a_time
def run_spice_real(netlist_text: str, vectors: list[str]) -> dict[str, list[float]]:
    """Run a SPICE netlist in libngspice and extract real vectors."""
    lib = _init_ngspice()
    if lib is None:
        raise Uncheckable("libngspice not found (install KiCad or set LIBNGSPICE_PATH)")
    _NG_LOG.clear()
    lines = [ln.strip() for ln in ("* board_graph auto-spice\n" + netlist_text + "\n.end").splitlines() if ln.strip()]
    arr = (ctypes.c_char_p * (len(lines) + 1))(*[ln.encode("utf-8") for ln in lines], None)
    lib.ngSpice_Command(b"destroy all")
    if lib.ngSpice_Circ(arr):
        raise Uncheckable("ngspice circuit load failed: " + " | ".join(_NG_LOG[-6:]))
    lib.ngSpice_Command(b"run")
    out: dict[str, list[float]] = {}
    for v in vectors:
        ptr = lib.ngGet_Vec_Info(v.encode("utf-8"))
        if not ptr or not ptr.contents.n or not ptr.contents.real:
            raise Uncheckable(f"ngspice vector {v!r} missing: " + " | ".join(_NG_LOG[-6:]))
        out[v] = [float(ptr.contents.real[k]) for k in range(ptr.contents.n)]
        if not all(map(math.isfinite, out[v])):  # every comparison with NaN is false, which would read as agreement
            raise Uncheckable(f"ngspice returned no number for {v}")
    return out


@_one_at_a_time
def run_spice_ac_peak(netlist_text: str, vector: str) -> float:
    """Run an AC sweep in libngspice and return max |vector|."""
    lib = _init_ngspice()
    if lib is None:
        raise Uncheckable("libngspice not found")
    _NG_LOG.clear()
    lines = [ln.strip() for ln in ("* board_graph auto-spice ac\n" + netlist_text + "\n.end").splitlines() if ln.strip()]
    arr = (ctypes.c_char_p * (len(lines) + 1))(*[ln.encode("utf-8") for ln in lines], None)
    lib.ngSpice_Command(b"destroy all")
    if lib.ngSpice_Circ(arr):
        raise Uncheckable("ngspice AC circuit load failed: " + " | ".join(_NG_LOG[-6:]))
    lib.ngSpice_Command(b"run")
    ptr = lib.ngGet_Vec_Info(vector.encode("utf-8"))
    if not ptr or not ptr.contents.n or not ptr.contents.comp:
        raise Uncheckable(f"ngspice AC vector {vector!r} missing")
    comp = ctypes.cast(ptr.contents.comp, ctypes.POINTER(_NgComplex))
    sizes = [math.hypot(comp[k].real, comp[k].imag) for k in range(ptr.contents.n)]
    if not all(map(math.isfinite, sizes)):
        raise Uncheckable(f"ngspice returned no number for {vector}")
    return max(sizes)


BULK_CAP_RE = re.compile(r"CP_|tant|elec|polymer|alum", re.I)
CERAMIC_CHIP_RE = re.compile(r"(^|:)C_\d{4}(_|$)")  # a few milliohm, far below what matters here


def _spice_node(name: str, mapping: dict[str, str], g: BoardGraph | None = None) -> str:
    if (g.is_gnd_net(name) if g is not None else is_ground(name)):
        return "0"
    if name not in mapping:
        mapping[name] = f"n{len(mapping) + 1}"
    return mapping[name]


# ---------------------------------------------------------------------------
# C5: Dynamics, Resonance, Inrush & Independent SPICE Cross-Verification
# ---------------------------------------------------------------------------

def _marked_and_effective_f(g: BoardGraph, cn: Any) -> tuple[float, float]:
    from board_graph import parse_si
    nom = parse_si(cn.value, "F") or 0.0
    if (own := cn.limits.get("c_eff_uf")) is not None:
        return nom, float(own) * 1e-6
    if nom >= 1e-6 and not BULK_CAP_RE.search(f"{cn.value} {cn.footprint} {cn.about}"):
        g.assume("dc-bias-30pct", "capacitors >= 1 uF keep 30% effective C under DC bias unless c_eff_uf is given")
        return nom, 0.3 * nom
    return nom, nom


def _output_capacitance_f(g: BoardGraph, b: dict[str, Any], out_net: str, f_hz: float | None = None) -> tuple[float, float]:
    """Return (c_f, esr_ohm) of the ground-referenced capacitors on out_net.

    With f_hz both come from the complex parallel impedance at that frequency: a 100 nF part with 5 mOhm must not
    short out the ESR of the bulk capacitor that really carries the ripple. Without f_hz: total C and the ESR of it all at high frequency.
    """
    caps: list[tuple[float, float]] = []
    blind: list[str] = []
    here = behind_shunt(g, out_net)
    for t in (t for n in here for t in g.nets[n].terminals):
        cn = g.nodes[t.ref]
        if not cn.is_a("C") or not cn.ends:
            continue
        if not any(g.is_gnd_net(x) for x in cn.ends) or not any(x in here for x in cn.ends):
            continue
        nom, c = _marked_and_effective_f(g, cn)
        if c <= 0:
            continue
        if cn.limits.get("esr_mohm") is None and ((nom >= 47e-6 and not CERAMIC_CHIP_RE.search(cn.footprint)) or BULK_CAP_RE.search(f"{cn.value} {cn.footprint} {cn.about}")):
            blind.append(f"{t.ref} ({cn.value})")
        caps.append((c, float(cn.limits.get("esr_mohm") or 0.0) / 1e3))
    if sum(c for c, _ in caps) < 1e-6:
        return 0.0, 0.0
    if blind:
        raise Uncheckable(f"esr_mohm of {', '.join(blind)} is needed: it sets the ripple and the damping on {short(out_net)}")
    w = 2.0 * math.pi * (f_hz or 1.0 / (2.0 * math.pi * 1e-9))
    z = 1.0 / sum(1.0 / complex(esr, -1.0 / (w * c)) for c, esr in caps)
    return (-1.0 / (w * z.imag), z.real) if f_hz else (sum(c for c, _ in caps), z.real)


def _check_min_cout(g: BoardGraph, b: dict[str, Any], out_net: str, add) -> None:
    """Regulators are only stable above the output capacitance their datasheet asks for."""
    need = g.nodes[b["ic"]].limits.get("c_out_min_uf")
    if need is None:
        return
    caps = [_marked_and_effective_f(g, g.nodes[t.ref]) for n in behind_shunt(g, out_net) for t in g.nets[n].terminals if g.nodes[t.ref].is_a("C") and any(g.is_gnd_net(x) for x in g.nodes[t.ref].other_nets(n))]
    marked, have = (1e6 * sum(c[k] for c in caps) for k in (0, 1))
    text = f"{short(out_net)} has {marked:.3g} uF marked and {have:.3g} uF effective, {b['ic']} needs at least {float(need):g} uF to stay stable"
    if marked < float(need):
        add("VIOLATION", b["name"], "min-output-cap", text)
    else:
        add("REVIEW" if have < float(need) else "INFO", b["name"], "min-output-cap", text + ("; read whether the datasheet means marked or effective" if have < float(need) else ""))


def ripple_pp(cap_mv: float, esr_mv: float) -> float:
    """Peak-to-peak ripple of a capacitor with ESR under a triangular current: the two parts peak at different moments."""
    return esr_mv if esr_mv >= 2.0 * cap_mv else cap_mv + esr_mv ** 2 / (4.0 * cap_mv) if cap_mv > 0 else 0.0


def _check_crystals(g: BoardGraph, target_block: str | None, add) -> int:
    """ST AN2867 crystal oscillator physics: load capacitance C_L match, gain margin GM >= 5, and drive level."""
    from board_graph import parse_si
    scope = target_block or "board"
    allowed = None if target_block is None else set().union(*(g.block_members(b) for b in g.blocks if b["name"] == target_block))
    checked = 0
    for ref, cn in sorted(g.nodes.items()):
        if not cn.is_a("Y") or re.search(r"oscillator|\bosc\d*|[TV]C?XO|MEMS", f"{cn.value} {cn.about}", re.I) or any(re.fullmatch(r"VDD|VCC|OUT\d?|ST|OE|EN", p.fn, re.I) for p in cn.pins.values()):
            continue  # an oscillator has its own amplifier
        if allowed is not None and ref not in allowed:
            continue
        lim = cn.limits
        f_hz = float(lim["freq_mhz"]) * 1e6 if lim.get("freq_mhz") else None
        if f_hz is None and (mf := re.search(r"(\d+(?:[.,]\d+)?)\s*(k|M)?Hz", cn.value, re.I)):
            mult = {"k": 1e3, "m": 1e6}.get((mf[2] or "").lower(), 1.0)
            f_hz = float(mf[1].replace(",", ".")) * mult
        cl_target_pf = float(lim["cl_pf"]) if lim.get("cl_pf") else None
        if cl_target_pf is None and (mc := re.search(r"(\d+(?:[.,]\d+)?)\s*pF", cn.value, re.I)):
            cl_target_pf = float(mc[1].replace(",", "."))
        checked += 1
        lack = [n for n, v in (("freq_mhz", f_hz), ("cl_pf", cl_target_pf), ("esr_ohm", lim.get("esr_ohm")), ("c0_pf", lim.get("c0_pf")), ("gm_ma_v", lim.get("gm_ma_v"))) if not v]
        if lack:
            add("MISSING", scope, "crystal-data", f"{ref} ({cn.value}): {', '.join(lack)} needed for load capacitance and start-up margin")
        non_gnd_nets = list(dict.fromkeys(p.net for p in cn.pins.values() if not g.is_gnd_net(p.net)))
        load_caps_pf: list[float] = []
        for xn in non_gnd_nets:
            c_pin = 0.0
            for t in g.nets[xn].terminals:
                cc = g.nodes[t.ref]
                if cc.is_a("C") and cc.ends and any(g.is_gnd_net(x) for x in cc.other_nets(xn)):
                    if cv := parse_si(cc.value, "F"):
                        c_pin += cv * 1e12
            if c_pin > 0:
                load_caps_pf.append(c_pin)
        if lim.get("c_stray_pf") is None:
            g.assume("crystal-stray-3pf", "3 pF stray capacitance at each crystal unless c_stray_pf is given")
        c_stray_pf = 3.0 if lim.get("c_stray_pf") is None else float(lim["c_stray_pf"])
        cl_actual_pf = c_stray_pf + float(lim.get("internal_load_pf") or 0.0)  # what the crystal really sees, never the wished value
        if len(load_caps_pf) == 2 or (not load_caps_pf and lim.get("internal_load_pf")):
            c1, c2 = load_caps_pf or (0.0, 0.0)
            cl_actual_pf += (c1 * c2) / (c1 + c2) if c1 + c2 > 0 else 0.0
            if cl_target_pf is not None:
                err = abs(cl_actual_pf - cl_target_pf) / cl_target_pf
                if err > 0.20:
                    add("VIOLATION", scope, "crystal-cl-mismatch",
                        f"{ref} ({cn.value}): effective C_L={cl_actual_pf:.1f} pF (C1={c1:g}, C2={c2:g}, C_stray={c_stray_pf:g} pF) deviates {100 * err:.0f}% from {cl_target_pf:g} pF target")
                elif err > 0.10:
                    add("REVIEW", scope, "crystal-cl-tight",
                        f"{ref} ({cn.value}): effective C_L={cl_actual_pf:.1f} pF vs {cl_target_pf:g} pF target ({100 * err:.0f}%)")
                else:
                    add("INFO", scope, "crystal-cl-ok",
                        f"{ref} ({cn.value}): effective C_L={cl_actual_pf:.1f} pF matches {cl_target_pf:g} pF target (C1={c1:g}, C2={c2:g} pF)")
        else:
            add("MISSING" if not load_caps_pf else "VIOLATION", scope, "crystal-caps-missing",
                f"{ref} ({cn.value}): found {len(load_caps_pf)}/2 GND-referenced load capacitors on crystal pins (set limits.internal_load_pf when the chip or the resonator has them inside)")
        if f_hz and cl_actual_pf > 0 and lim.get("esr_ohm") and lim.get("c0_pf"):
            esr = float(lim["esr_ohm"])
            c_tot = (float(lim["c0_pf"]) + cl_actual_pf) * 1e-12
            if lim.get("gm_ma_v"):
                gm = float(lim["gm_ma_v"]) * 1e-3
                gm_crit = 4.0 * esr * ((2.0 * math.pi * f_hz) ** 2) * (c_tot ** 2)
                margin = gm / max(gm_crit, 1e-15)
                if margin < 5.0:
                    add("VIOLATION", scope, "crystal-gain-margin",
                        f"{ref}: ST AN2867 gain margin {margin:.2f}x < 5.0x (gm_crit={gm_crit * 1e3:.2f} mA/V, gm={gm * 1e3:.2f} mA/V)")
                else:
                    add("INFO", scope, "crystal-gain-ok", f"{ref}: ST AN2867 gain margin {margin:.1f}x >= 5.0x")
            if lim.get("vpp") and lim.get("dl_max_uw"):
                vpp = float(lim["vpp"])
                dl_uw = 0.5 * esr * ((math.pi * f_hz * vpp * c_tot) ** 2) * 1e6
                if dl_uw > float(lim["dl_max_uw"]):
                    add("VIOLATION", scope, "crystal-overdrive",
                        f"{ref}: drive level {dl_uw:.1f} uW > limit {float(lim['dl_max_uw']):g} uW (add R_ext series resistor)")
    return checked


def _spice_verify_buck_switching(
    vin: float, vout: float, i_out: float, ind: float, dcr: float, f_hz: float, c_eff: float, esr: float
) -> tuple[float, float, float, float]:
    """Run switched-mode transient buck simulation in libngspice; return (ripple_i, peak_i, rms_i, v_ripple_mv)."""
    duty = min(0.99, max(0.002, (vout / vin) * (1.0 + dcr * i_out / max(vout, 1e-3))))
    period = 1.0 / f_hz
    r_load = vout / max(i_out, 1e-6)
    edge = min(1e-9, 0.1 * duty * period)
    n_cyc = 250
    esr_val = max(esr, 1e-6)
    net = (
        f"vin in 0 {vin:.9g}\n"
        f"vg g 0 pulse(0 1 0 {edge:.9g} {edge:.9g} {duty * period - edge:.9g} {period:.9g})\n"
        f"s1 in sw g 0 ms1\n"
        f"s2 sw 0 0 g ms2\n"
        f".model ms1 sw(vt=.5 vh=.01 ron=1u roff=1e9)\n"
        f".model ms2 sw(vt=-.5 vh=.01 ron=1u roff=1e9)\n"
        f"l1 sw lx {ind:.9g} ic={i_out - (vin - vout) * duty * period / ind / 2.0:.9g}\n"  # start at the valley, as in steady state
        f"rdcr lx out {max(dcr, 1e-6):.9g}\n"
        f"resr out ctop {esr_val:.9g}\n"
        f"c1 ctop 0 {c_eff:.9g} ic={vout:.9g}\n"
        f"rload out 0 {r_load:.9g}\n"
        f".tran {period / 60:.9g} {n_cyc * period:.9g} {(n_cyc - 6) * period:.9g} {period / 100:.9g} uic"
    )
    r = run_spice_real(net, ["time", "i(l1)", "v(out)"])
    t, il, vo = r["time"], r["i(l1)"], r["v(out)"]
    dt_tot = max(t[-1] - t[0], 1e-18)
    il_rms = math.sqrt(sum((il[k] * il[k] + il[k - 1] * il[k - 1]) / 2.0 * (t[k] - t[k - 1]) for k in range(1, len(t))) / dt_tot)
    # Output ripple of the last full cycle, without the slow LC settling that still runs underneath it
    k0 = next(k for k in range(len(t)) if t[k] >= t[-1] - period)
    slope = (vo[-1] - vo[k0]) / max(t[-1] - t[k0], 1e-18)
    flat = [vo[k] - slope * (t[k] - t[k0]) for k in range(k0, len(t))]
    return max(il) - min(il), max(il), il_rms, 1e3 * (max(flat) - min(flat))


def check_c5_dynamics_spice(
    g: BoardGraph,
    target_block: str | None = None,
    allow_no_spice: bool = False,
) -> CheckSummary:
    from board_graph import Finding, _summarize, note_if_nothing_checked, parse_range, parse_si

    findings: list[Finding] = []
    scope = target_block or "board"
    add = lambda lv, sc, rule, txt: findings.append(Finding("c5_dynamics_spice", lv, sc, rule, txt))

    selected = [b for b in g.blocks if target_block is None or b["name"] == target_block]
    sol = getattr(g, "solution", {}) or {}
    amps_cont = sol.get("amps_cont", {})
    amps_peak = sol.get("amps_peak", {})

    def out_i(b: dict[str, Any], peak: bool = False) -> float:
        cache = amps_peak if peak else amps_cont
        down = cache.get(g.resolve_net(str(b["out"])), 0.0) if b.get("out") else 0.0
        return max(down, float(b.get("current_a") or 0.0), float(b.get("peak_a") or 0.0) if peak else 0.0)

    # 1. Analytic dynamics: buck ripple & resonance, LC filter Middlebrook damping, start-up inrush, hot-plug energy, crystals
    dyn_count = 0
    spice_filter_checks: list[tuple[str, float, float, float, float, float | None, float | None, float]] = []
    spice_buck_checks: list[tuple[str, float, float, float, float, float, float, float, float, float]] = []
    crys_count = _check_crystals(g, target_block, add)

    # Nominal rail capacitance map for start-up and hot-plug checks
    nom_cap_by_net: dict[str, float] = defaultdict(float)
    for ref, cn in g.nodes.items():
        if cn.is_a("C") and cn.ends and (cv := parse_si(cn.value, "F")):
            ends = cn.ends
            if any(g.is_gnd_net(x) for x in ends):
                non_gnd = [x for x in ends if not g.is_gnd_net(x)]
                if len(non_gnd) == 1:
                    nom_cap_by_net[non_gnd[0]] += cv

    for b in selected:
        bt, name = b["type"], b["name"]
        try:
            if bt == "buck":
                dyn_count += 1
                ic = b["ic"]
                p = _node_limits(g, ic, "buck")
                hit = g.coil_of(b)
                if not hit:
                    raise Uncheckable(f"no inductor on switch pin of {ic}")
                coil_ref, _, out_net = hit
                q = _node_limits(g, coil_ref, "inductor")
                ind = parse_si(g.nodes[coil_ref].value, "H")
                if not ind:
                    raise Uncheckable(f"{coil_ref}: inductance missing in value")
                lo, hi = _block_v_range(g, str(b["in"]))
                vmin, vmax = _block_v_range(g, str(b["out"]))
                fmin = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")[0] * 1e3
                if parse_range(p["fsw_khz"])[0] == parse_range(p["fsw_khz"])[1]:
                    fmin *= 0.85
                l_tol = float(q.get("tol", 0.2))
                v_rip = min(vmax, max(vmin, hi / 2.0))  # ripple peaks at half the input
                ripple = v_rip * (1.0 - v_rip / hi) / (ind * (1.0 - l_tol) * fmin) if hi > v_rip else 0.0
                c_eff, esr_eq = _output_capacitance_f(g, b, out_net, fmin)
                if c_eff <= 0:
                    add("VIOLATION", name, "no-output-cap", f"no effective output capacitor >= 1 uF on {short(out_net)}")
                else:
                    rip_cap_mv = 1e3 * ripple / (8.0 * fmin * c_eff)
                    rip_esr_mv = 1e3 * ripple * esr_eq
                    rip_mv = ripple_pp(rip_cap_mv, rip_esr_mv)
                    rip_lim = float(b.get("ripple_max_mv") or 10.0 * vmax)
                    if b.get("ripple_max_mv") is None:
                        g.assume("buck-ripple-1pct", "buck ripple limit defaults to 1% of V_out unless ripple_max_mv is given")
                    if ripple_pp(rip_cap_mv, rip_esr_mv) > rip_lim:
                        add("VIOLATION", name, "ripple-exceeded",
                            f"output ripple {rip_mv:.1f} mV (cap {rip_cap_mv:.1f} + ESR {rip_esr_mv:.1f} mV) > limit {rip_lim:g} mV")
                    elif rip_mv > 0.8 * rip_lim:
                        add("REVIEW", name, "ripple-tight", f"output ripple {rip_mv:.1f} mV of {rip_lim:g} mV")
                    _check_min_cout(g, b, out_net, add)
                    f0_khz = 1.0 / (2.0 * math.pi * math.sqrt(ind * c_eff)) / 1e3
                    add("INFO", name, "lc-resonance", f"output LC resonance {f0_khz:.1f} kHz with {c_eff * 1e6:.1f} uF effective")
                    i_c = out_i(b, False)
                    if i_c > 0.01 and hi > vmax:
                        f_nom = sum(parse_range(p["fsw_khz"])) / 2.0 * 1e3
                        v_nom = (vmin + vmax) / 2.0
                        dcr_ohm = float(q["dcr_mohm"]) / 1e3
                        an_rip_nom = v_nom * (1.0 - v_nom / hi) / (ind * f_nom)
                        spice_buck_checks.append((name, hi, v_nom, i_c, ind, dcr_ohm, f_nom, c_eff, esr_eq, an_rip_nom))
                # Start-up soft-start inrush peak
                t_ss = p.get("t_ss_ms")
                if not t_ss:
                    add("REVIEW", name, "startup-unknown", f"{ic}: t_ss_ms (soft-start time) is not given, so the start-up current into {1e6 * nom_cap_by_net.get(out_net, 0.0):.0f} uF was not judged")
                else:
                    c_tot = nom_cap_by_net.get(out_net, 0.0)
                    i_load_ss = float(b.get("startup_load_a", out_i(b, False)))
                    i_ss = c_tot * vmax / (float(t_ss) / 1e3) + i_load_ss + ripple / 2.0
                    i_cap = min(float(p["ilim_min"]), float(q["isat_a"]))
                    if i_ss > i_cap:
                        bare = c_tot * vmax / (float(t_ss) / 1e3) + ripple / 2.0
                        lv = "REVIEW" if b.get("startup_load_a") is None and bare <= i_cap else "VIOLATION"
                        add(lv, name, "startup-inrush",
                            f"start-up peak {i_ss:.2f} A ({c_tot * 1e6:.0f} uF in {t_ss:g} ms + load + ripple/2) exceeds {i_cap:.2f} A")

            elif bt == "boost":
                dyn_count += 1
                ic = b["ic"]
                p = _node_limits(g, ic, "boost")
                hit = g.coil_of(b)
                ind = parse_si(g.nodes[hit[0]].value, "H") if hit else None
                if not ind:
                    raise Uncheckable(f"{ic}: no boost inductor with a readable value")
                lo = _block_v_range(g, str(b["in"]))[0]
                out_net = g.resolve_net(str(b["out"]))
                vmin, vmax = _block_v_range(g, out_net)
                f_lo, f_hi = parse_range(p["fsw_khz"], f"{ic}.fsw_khz")
                fmin = f_lo * 1e3 * (0.85 if f_lo == f_hi else 1.0)
                c_eff, esr_eq = _output_capacitance_f(g, b, out_net, fmin)
                i_o = out_i(b, True)
                duty = 1.0 - lo / vmax
                if c_eff <= 0:
                    add("VIOLATION", name, "no-output-cap", f"no effective output capacitor >= 1 uF on {short(out_net)}")
                elif duty <= 0 or i_o <= 0:
                    raise Uncheckable(f"no load current on {short(out_net)}, or V_in is not below V_out")
                else:  # the capacitor alone feeds the load while the switch is on
                    ic_w, l_w, _ = _boost_loss_w(g, b, i_o, lo, vmax)
                    l_tol = float(g.nodes[hit[0]].limits.get("tol", 0.2))
                    i_pk = (vmax * i_o + ic_w + l_w) / lo + lo * duty / (2.0 * ind * (1.0 - l_tol) * fmin)
                    rip_mv = 1e3 * (i_o * duty / (fmin * c_eff) + i_pk * esr_eq)
                    rip_lim = float(b.get("ripple_max_mv") or 10.0 * vmax)
                    if b.get("ripple_max_mv") is None:
                        g.assume("boost-ripple-1pct", "boost ripple limit defaults to 1% of V_out unless ripple_max_mv is given")
                    add("VIOLATION" if rip_mv > rip_lim else "REVIEW" if rip_mv > 0.8 * rip_lim else "INFO", name, "boost-ripple",
                        f"output ripple {rip_mv:.1f} mV of {rip_lim:g} mV at V_in={lo:g} V (D={duty:.2f})")
                    _check_min_cout(g, b, out_net, add)
                    f_rhp = (vmin / i_o) * (1.0 - duty) ** 2 / (2.0 * math.pi * ind) / 1e3
                    add("INFO", name, "boost-rhp-zero", f"right-half-plane zero at {f_rhp:.1f} kHz: loop crossover must stay well below it")

            elif bt == "buck_boost":
                dyn_count += 1
                if out_i(b, True) <= 0:
                    raise Uncheckable("no load current: give current_a or add the load blocks on its output")
                buck_boost_dynamics(g, b, out_i(b, False), out_i(b, True), sum(nom_cap_by_net.get(n, 0.0) for n in behind_shunt(g, g.resolve_net(str(b["out"])))), add)

            elif bt == "linear":
                _check_min_cout(g, b, g.resolve_net(str(b["out"])), add)
                dyn_count += g.nodes[b["ic"]].limits.get("c_out_min_uf") is not None

            elif bt in ("half_bridge", "three_phase_bridge"):
                add("REVIEW", name, "bridge-dynamics", "DC-link ripple current, dead time, and turn-off overshoot are not calculated here; simulate or measure them")

            elif bt == "filter":
                dyn_count += 1
                lref = b["l"]
                p = _node_limits(g, lref, "filter")
                ind = parse_si(g.nodes[lref].value, "H")
                out_net = g.resolve_net(str(b["out"]))
                c_eff = _output_capacitance_f(g, b, out_net)[0]
                esr_eq = _output_capacitance_f(g, b, out_net, 1.0 / (2.0 * math.pi * math.sqrt(ind * c_eff)))[1] if ind and c_eff > 0 else 0.0
                if not ind or c_eff <= 0:
                    raise Uncheckable(f"filter '{name}' needs inductance on {lref} and >=1 uF capacitance on {short(out_net)}")
                i_pk = amps_peak.get(out_net, 0.0) or float(b.get("current_a") or 0.0)
                lo = _block_v_range(g, out_net)[0]
                if i_pk <= 0:
                    raise Uncheckable(f"filter '{name}' has no load current on {short(out_net)}")
                r_l = float(p["dcr_mohm"]) / 1e3
                r_d = float(b["damping_ohm"]) if b.get("damping_ohm") is not None else None
                c_d = float(b["damping_c_uf"]) * 1e-6 if b.get("damping_c_uf") is not None else None
                if (r_d is None) != (c_d is None):
                    raise Uncheckable(f"filter '{name}': damping_ohm and damping_c_uf must be provided together")
                w0 = 1.0 / math.sqrt(ind * c_eff)
                peak_z = 0.0
                for k in range(-300, 301):
                    w = w0 * 10.0 ** (k / 200.0)
                    y = 1.0 / complex(r_l, w * ind) + 1.0 / complex(esr_eq, -1.0 / (w * c_eff))
                    if r_d is not None and c_d is not None:
                        y += 1.0 / complex(r_d, -1.0 / (w * c_d))
                    peak_z = max(peak_z, 1.0 / abs(y))
                z_in = lo / i_pk
                if peak_z > z_in:
                    add("VIOLATION", name, "filter-unstable", f"filter |Z_out| peak {peak_z:.2f} ohm > converter |Z_in| {z_in:.2f} ohm (Middlebrook oscillation risk)")
                elif peak_z > 0.5 * z_in:
                    add("REVIEW", name, "filter-damping-tight", f"filter |Z_out| peak {peak_z:.2f} ohm > 50% of |Z_in| {z_in:.2f} ohm")
                else:
                    add("INFO", name, "filter-damping", f"filter |Z_out| peak {peak_z:.2f} ohm <= 50% of |Z_in| {z_in:.2f} ohm (f0={w0 / 2 / math.pi / 1e3:.1f} kHz)")
                spice_filter_checks.append((name, ind, r_l, c_eff, esr_eq, r_d, c_d, peak_z))
        except Uncheckable as exc:
            add("UNCHECKABLE", name, "dynamics-input", str(exc))

    # Hot-plug input capacitor energy check
    if target_block is None:
        for sname in g.supplies:
            try:
                snet = g.resolve_net(sname)
                v_hi = _block_v_range(g, snet)[1]
                c_in = nom_cap_by_net.get(snet, 0.0)
                if c_in > 0:
                    joule = 0.5 * c_in * v_hi * v_hi
                    if joule > 0.1:
                        add("REVIEW", "board", "hotplug-inrush", f"{short(snet)} has {c_in * 1e6:.0f} uF nominal ({joule:.2f} J at {v_hi:g} V); verify precharge/inrush limiting")
            except Uncheckable:
                pass

    # 2. Independent SPICE Cross-Verification (libngspice)
    spice_checks_done = 0
    if find_libngspice() is None:
        lv = "REVIEW" if allow_no_spice else "UNCHECKABLE"
        add(lv, scope, "spice-unavailable", "libngspice not found: independent SPICE cross-verification did not run")
        return _summarize("c5_dynamics_spice", "C5 Dynamics, Resonance & SPICE Cross-Check", findings,
                          f"{dyn_count} dynamic blocks; SPICE unavailable")

    # 2a) Cross-check C3 MNA linear resistor network in libngspice
    if sol.get("corners"):
        c1 = sol["corners"][1]
        mna_v = c1["mna_volts"]
        fixed_v = c1["volts"]
        # Find intermediate nets solved by MNA that were NOT fixed boundaries
        inter_nets = [n for n in sorted(mna_v) if n not in fixed_v and not g.is_gnd_net(n)]
        if inter_nets:
            nmap: dict[str, str] = {}
            sp_lines: list[str] = []
            # Voltage sources for every fixed non-GND net
            for i, (fn, fv) in enumerate(sorted(fixed_v.items())):
                if g.is_gnd_net(fn):
                    continue
                sp_lines.append(f"vsrc{i} {_spice_node(fn, nmap, g)} 0 {fv:.9g}")
            # Every resistor whose endpoints are in mna_v
            rcnt = 0
            for ref, cn in sorted(g.nodes.items()):
                if not cn.is_a("R") or not cn.ends:
                    continue
                rv = ohms(cn.value)
                if rv is None or rv < 0:
                    continue
                rv = max(rv, 1e-6)
                ends = cn.ends
                if ends[0] in mna_v and ends[1] in mna_v and ends[0] != ends[1]:
                    rcnt += 1
                    sp_lines.append(f"r{rcnt} {_spice_node(ends[0], nmap, g)} {_spice_node(ends[1], nmap, g)} {rv:.9g}")
            # Optional pin input resistances to GND
            from bg_checks import _pin_spec_for
            for u in inter_nets:
                for t in g.nets[u].terminals:
                    ps = _pin_spec_for(g.nodes[t.ref], t)
                    if ps.get("r_in_ohm") and float(ps["r_in_ohm"]) > 0:
                        rcnt += 1
                        sp_lines.append(f"rin{rcnt} {_spice_node(u, nmap, g)} 0 {float(ps['r_in_ohm']):.9g}")
            if rcnt > 0:
                sp_lines.append(".op")
                vecs = [f"v({nmap[u]})" for u in inter_nets if u in nmap]
                try:
                    res = run_spice_real("\n".join(sp_lines), vecs)
                    max_diff = 0.0
                    worst_net = short(inter_nets[0])
                    for u in inter_nets:
                        if u not in nmap:
                            continue
                        sv = res[f"v({nmap[u]})"][0]
                        mv = mna_v[u]
                        diff = abs(sv - mv)
                        if diff > max_diff:
                            max_diff, worst_net = diff, short(u)
                        if diff > max(0.01, 0.01 * abs(sv)):
                            add("VIOLATION", "board", "spice-mna-divergence",
                                f"MNA vs ngspice mismatch on {short(u)}: MNA={mv:.4f} V, ngspice={sv:.4f} V (diff={diff:.4f} V)")
                    spice_checks_done += 1
                    add("INFO", "board", "spice-mna-verified",
                        f"ngspice solved the same resistor network for {len(vecs)} MNA node(s) (max diff {max_diff:.5f} V on {worst_net})")
                except Uncheckable as exc:
                    add("UNCHECKABLE", "board", "spice-mna-error", str(exc))

        # 2b) Cross-check whole-board DC power balance in libngspice (using behavioral constant-power sources)
        try:
            sp_lines = []
            nmap = {}
            feed_vsrcs: list[tuple[str, str, float]] = []
            for idx, fnet in enumerate(sorted(sol["feeds"])):
                vval = c1["volts"][fnet]
                vname = f"vfeed{idx}"
                sp_lines.append(f"{vname} {_spice_node(fnet, nmap, g)} 0 {vval:.9g}")
                feed_vsrcs.append((vname, fnet, vval))
            # Create voltage sources for regulated rails, series elements for fuses/diodes/switches, and current/B sinks for loads & converters
            bidx = 0
            for net, blk in sol["makers"].items():
                if net in sol["feeds"]:
                    continue
                bt = blk["type"]
                in_n = _spice_node(g.resolve_net(str(blk["in"])), nmap, g)
                out_n = _spice_node(net, nmap, g)
                if bt in ("buck", "boost", "buck_boost", "linear"):
                    vreg = c1["volts"][net]
                    bidx += 1
                    sp_lines.append(f"vreg{bidx} {out_n} 0 {vreg:.9g}")
                    # Input current drawn by converter = (P_out + P_loss) / V_in (buck/boost) or I_out + I_q (linear)
                    amps_here = f"(-i(vreg{bidx}))"  # taken from the SPICE solution, so a load C3 forgot shows up as a difference
                    if float(blk.get("current_a") or 0.0) > c1["amps"].get(net, 0.0):
                        sp_lines.append(f"iown{bidx} {out_n} 0 {float(blk['current_a']) - c1['amps'].get(net, 0.0):.9g}")
                    p_loss = c1["loss_by_block"].get(blk["name"], 0.0)
                    if bt in COIL_TYPES:
                        sp_lines.append(f"bconv{bidx} {in_n} 0 i=({vreg:.9g}*{amps_here}+{p_loss:.9g})/v({in_n})")
                    else:
                        iq = float((g.nodes[blk["ic"]].limits.get("iq_ma") if blk.get("ic") in g.nodes else 0) or 0) / 1e3
                        sp_lines.append(f"bconv{bidx} {in_n} 0 i={amps_here}+{iq:.9g}")
                else:
                    pref = blk.get("part") or blk.get("l") or ""
                    p = g.nodes[pref].limits if pref in g.nodes else {}
                    r_key = {"filter": "dcr_mohm", "switch": "rds_hot_mohm"}.get(bt, "r_mohm")
                    r_ohm = max(float(p.get(r_key) or 0.0) / 1e3 / max(1, len(g.twins(blk))), 1e-6)
                    vf = float(p.get("vf_v") or 0.0)
                    bidx += 1
                    if float(blk.get("current_a") or 0.0) > c1["amps"].get(net, 0.0):
                        sp_lines.append(f"iown{bidx} {out_n} 0 {float(blk['current_a']) - c1['amps'].get(net, 0.0):.9g}")
                    if vf > 0:
                        mid = f"smid{bidx}"
                        sp_lines.append(f"vdrop{bidx} {in_n} {mid} {vf:.9g}")
                        sp_lines.append(f"rser{bidx} {mid} {out_n} {r_ohm:.9g}")
                    else:
                        sp_lines.append(f"rser{bidx} {in_n} {out_n} {r_ohm:.9g}")
            # Sink blocks (loads, half_bridge, three_phase_bridge, terminal switch)
            for idx, blk in enumerate(g.blocks):
                bt = blk["type"]
                if not blk.get("in") or bt in NO_DRAW or not is_sink(blk):
                    continue
                in_net = g.resolve_net(str(blk["in"]))
                amps_val = float((blk.get("current_a") if blk.get("bus_current_a") is None else blk["bus_current_a"]) or 0.0)
                if bt == "led":
                    amps_val = led_amps(g, blk, _block_v_range(g, in_net)[1]) * float(blk.get("duty", 1.0))
                if amps_val > 0:
                    sp_lines.append(f"iload{idx} {_spice_node(in_net, nmap, g)} 0 {amps_val:.9g}")
            if feed_vsrcs:
                sp_lines.append(".op")
                vecs = [f"i({vn})" for vn, _, _ in feed_vsrcs]
                res = run_spice_real("\n".join(sp_lines), vecs)
                p_spice = sum(-res[f"i({vn})"][0] * vv for vn, _, vv in feed_vsrcs)
                p_c3 = c1["p_in"]
                rel = abs(p_spice - p_c3) / max(p_c3, 1e-9)
                spice_checks_done += 1
                if rel > 0.02 and abs(p_spice - p_c3) > 0.02:
                    add("VIOLATION", "board", "spice-power-divergence",
                        f"whole-board P_in mismatch: C3={p_c3:.3f} W vs ngspice={p_spice:.3f} W ({100 * rel:.1f}%)")
                else:
                    add("INFO", "board", "spice-power-consistent",
                        f"ngspice reproduces the C3 operating point: {p_c3:.3f} W vs {p_spice:.3f} W ({100 * rel:.2f}% diff); it uses the same loss estimates, so it proves the current sums, not the losses")
        except Uncheckable as exc:
            add("UNCHECKABLE", "board", "spice-power-error", str(exc))

    # 2c) Cross-check LC filter peak impedance in libngspice AC sweep
    for fname, ind, r_l, c_eff, esr_eq, r_d, c_d, analytic_pk in spice_filter_checks:
        f0 = 1.0 / (2.0 * math.pi * math.sqrt(ind * c_eff))
        f_lo = max(1.0, f0 / 30.0)
        f_hi = f0 * 30.0
        ac_lines = [
            "i1 0 o ac 1",
            f"l1 o a {ind:.9g}",
            f"r1 a 0 {max(r_l, 1e-6):.9g}",
            f"resr o e {max(esr_eq, 1e-6):.9g}",
            f"c1 e 0 {c_eff:.9g}",
        ]
        if r_d is not None and c_d is not None:
            ac_lines += [f"r2 o b {r_d:.9g}", f"c2 b 0 {c_d:.9g}"]
        ac_lines.append(f".ac dec 400 {f_lo:.6g} {f_hi:.6g}")
        try:
            sp_pk = run_spice_ac_peak("\n".join(ac_lines), "v(o)")
            rel = abs(sp_pk - analytic_pk) / max(sp_pk, 1e-9)
            spice_checks_done += 1
            if rel > 0.05:
                add("VIOLATION", fname, "spice-filter-divergence",
                    f"LC filter |Z_out| mismatch: analytic={analytic_pk:.3f} ohm vs ngspice AC={sp_pk:.3f} ohm ({100 * rel:.1f}%)")
            else:
                add("INFO", fname, "spice-filter-verified",
                    f"ngspice AC verified |Z_out| peak: analytic={analytic_pk:.3f} ohm vs ngspice={sp_pk:.3f} ohm ({100 * rel:.2f}% diff)")
        except Uncheckable as exc:
            add("UNCHECKABLE", fname, "spice-filter-error", str(exc))

    # 2d) Cross-check switched-mode buck transient waveforms (ripple I, peak I, RMS I) in libngspice .tran
    for bname, vin_hi, v_nom, i_c, ind, dcr_ohm, f_nom, c_eff, esr_eq, an_rip in spice_buck_checks:
        try:
            sp_rip, sp_pk, sp_rms, sp_vrip = _spice_verify_buck_switching(vin_hi, v_nom, i_c, ind, dcr_ohm, f_nom, c_eff, esr_eq)
            an_pk = i_c + an_rip / 2.0
            rel_i = abs(sp_rip - an_rip) / max(sp_rip, 1e-6)
            rel_pk = abs(sp_pk - an_pk) / max(sp_pk, 1e-6)
            spice_checks_done += 1
            v_calc = ripple_pp(1e3 * an_rip / (8.0 * f_nom * c_eff), 1e3 * an_rip * esr_eq)
            if abs(sp_vrip - v_calc) > 0.15 * v_calc + 0.5:
                add("VIOLATION", bname, "spice-buck-divergence", f"output ripple: ngspice {sp_vrip:.1f} mV, calculated {v_calc:.1f} mV")
            if rel_i > 0.08 or rel_pk > 0.05:
                add("VIOLATION", bname, "spice-buck-divergence",
                    f"switched buck ngspice mismatch: dI analytic={an_rip:.3f} A vs ngspice={sp_rip:.3f} A, peak {an_pk:.3f} vs {sp_pk:.3f} A")
            else:
                add("INFO", bname, "spice-buck-verified",
                    f"ngspice switching .tran verified buck: dI={sp_rip:.3f} A ({100 * rel_i:.1f}% diff), I_pk={sp_pk:.3f} A, I_rms={sp_rms:.3f} A, dV={sp_vrip:.1f} mV")
        except Uncheckable as exc:
            add("UNCHECKABLE", bname, "spice-buck-error", str(exc))

    if not dyn_count and not crys_count and not spice_checks_done:
        note_if_nothing_checked(g, add, "c5", "no converter, filter, crystal, or solvable network")
    return _summarize("c5_dynamics_spice", "C5 Dynamics, Resonance & SPICE Cross-Check", findings,
                      f"{dyn_count} dynamic blocks, {crys_count} crystal(s), {spice_checks_done} ngspice run(s)")


# ---------------------------------------------------------------------------
# C6: Coupled Electro-Thermal Fixed-Point Solver & Thermal Runaway Detection
# ---------------------------------------------------------------------------

def check_c6_electro_thermal(g: BoardGraph, include_copper: bool = False) -> CheckSummary:
    """Solve coupled P_loss(T_J) <-> T_J = T_ambient + dT_enclosure + R_thJA * P_loss iteratively.

    R_DS(on)(T_J) = R_DS(T_ref) * (1 + alpha * (T_J - 25)) / (1 + alpha * (T_ref - 25)); T_ref is 25 C, or 125 C for a hot value.
    Detects positive-feedback thermal runaway when T_J diverges or exceeds 300 C.
    """
    from board_graph import Finding, _summarize

    findings: list[Finding] = []
    add = lambda lv, sc, rule, txt: findings.append(Finding("c6_electro_thermal", lv, sc, rule, txt))

    ta_max = g.ambient_c[1] if g.ambient_c else 25.0
    enc_rth = float(g.spec.get("enclosure_c_per_w") or 0.0)

    def _eff_rth(lim: dict[str, Any], in_group: bool = False) -> float | None:
        """Return effective junction-to-ambient thermal resistance from rth_ja OR (rth_jc + rth_cs + rth_sa)."""
        if lim.get("rth_jc") is not None and lim.get("rth_sa") is not None:
            return float(lim["rth_jc"]) + float(lim.get("rth_cs") or 0.0) + float(lim["rth_sa"])
        if lim.get("rth_ja") is not None:
            return float(lim["rth_ja"])
        if in_group and lim.get("rth_jc") is not None:
            return float(lim["rth_jc"]) + float(lim.get("rth_cs") or 0.0)
        return None

    # Identify all thermal-tracked semiconductor refs, dual-die packages, and shared-heatsink/copper thermal groups
    thermal_refs: dict[str, tuple[str, dict[str, Any], float]] = {}  # ref -> (block_name, limits, rth_eff)
    block_group_rth: dict[str, float] = {}
    for b in g.blocks:
        bt, name = b["type"], b["name"]
        grouped = b.get("thermal_group_rth_c_per_w") is not None
        if grouped:
            block_group_rth[name] = float(b["thermal_group_rth_c_per_w"])
        if bt in ("buck", "boost", "linear") and b.get("ic") in g.nodes:
            lim = g.nodes[b["ic"]].limits
            if (rth := _eff_rth(lim, grouped)) and lim.get("tj_max"):
                thermal_refs[b["ic"]] = (name, lim, rth)
        elif bt == "buck_boost":
            for r in [b.get("ic"), *transistors(buck_boost_legs(g, b))]:
                lim = g.nodes[r].limits if r in g.nodes else {}
                if (rth := _eff_rth(lim, grouped)) and lim.get("tj_max"):
                    thermal_refs[r] = (name, lim, rth)
        elif bt in ("series", "switch") and b.get("part") in g.nodes:
            for r in (x for x in g.twins(b) if x in g.nodes):
                lim = g.nodes[r].limits
                if (rth := _eff_rth(lim, grouped)) and lim.get("tj_max"):
                    thermal_refs[r] = (name, lim, rth)
        elif bt == "half_bridge":
            hi_r, lo_r = b.get("high"), b.get("low")
            for r in dict.fromkeys(x for x in (hi_r, lo_r) if x and x in g.nodes):
                lim = g.nodes[r].limits
                if (rth := _eff_rth(lim, grouped)) and lim.get("tj_max"):
                    thermal_refs[r] = (name, lim, rth)
        elif bt == "three_phase_bridge":
            for r in dict.fromkeys((b.get("high_fets") or []) + (b.get("low_fets") or [])):
                if r in g.nodes:
                    lim = g.nodes[r].limits
                    if (rth := _eff_rth(lim, grouped)) and lim.get("tj_max"):
                        thermal_refs[r] = (name, lim, rth)

    for b in g.blocks:
        refs = [b.get(k) for k in ("ic", "high", "low")] + list(b.get("high_fets") or []) + list(b.get("low_fets") or [])
        if b["type"] == "buck_boost":
            refs += transistors(buck_boost_legs(g, b))
        if b["type"] in ("buck", "boost", "buck_boost", "linear", "switch", "half_bridge", "three_phase_bridge"):
            for r in dict.fromkeys(x for x in refs + g.twins(b) if x and x not in thermal_refs):
                add("MISSING", b["name"], "thermal-data", f"{r}: tj_max and rth_ja (or rth_jc + rth_sa) are needed; its temperature is not judged")
        elif b["type"] == "series" and b.get("part") in g.nodes and b["part"] not in thermal_refs:
            lim = g.nodes[b["part"]].limits
            if not lim.get("p_max_w") and not g.nodes[b["part"]].is_a("F"):
                add("MISSING" if lim.get("vf_v") or lim.get("r_mohm") else "REVIEW", b["name"], "thermal-data", f"{b['part']}: no p_max_w and no tj_max + rth_ja; its heat is not judged")

    if not thermal_refs:
        add("UNCHECKABLE", "board", "no-thermal-nodes", "no components with rth_ja and tj_max found for electro-thermal loop")
        return _summarize("c6_electro_thermal", "C6 Coupled Electro-Thermal Network", findings, "0 thermal nodes")

    # Coupled electro-thermal iteration for worst corner across (0, 1)
    tj_by_ref: dict[str, float] = {r: ta_max for r in thermal_refs}
    worst_tj: dict[str, tuple[float, float, float]] = {}  # ref -> (tj, watts, t_air)

    burnt: set[str] = set()
    for corner in (0, 1):
        runaway_refs: set[str] = set()
        tj = {r: ta_max for r in thermal_refs}
        converged = False
        last_sol: dict[str, Any] | None = None
        t_air = ta_max
        for _ in range(35):
            rds_scale: dict[str, float] = {}
            for r, (_, lim, _) in thermal_refs.items():
                alpha = 0.006 if lim.get("rds_alpha") is None else float(lim["rds_alpha"])
                # rds_hot_mohm is a hot value by name: scaling it again from 25 C would count the heating twice
                t_ref = float(lim["rds_ref_c"]) if lim.get("rds_ref_c") is not None else (125.0 if lim.get("rds_is_hot", lim.get("rds_hot_mohm") is not None) else 25.0)
                rds_scale[r] = max(0.3, 1.0 + alpha * (tj[r] - 25.0)) / (1.0 + alpha * (t_ref - 25.0))  # alpha is defined at 25 C
            try:
                sol = solve_power_network(g, rds_scale_by_ref=rds_scale, include_copper_parasitics=include_copper)
            except Uncheckable as exc:
                add("UNCHECKABLE", "board", "thermal-solve", str(exc))
                return _summarize("c6_electro_thermal", "C6 Coupled Electro-Thermal Network", findings, "solve failed")
            c = sol["corners"][corner]
            last_sol = c
            t_air = ta_max + c["p_loss"] * enc_rth
            group_watts: dict[str, float] = defaultdict(float)
            for r, (bname, _, _) in thermal_refs.items():
                if bname in block_group_rth:
                    group_watts[bname] += c["ic_loss_by_ref"].get(r, 0.0)
            new_tj: dict[str, float] = {}
            max_step = 0.0
            for r, (bname, lim, rth_eff) in thermal_refs.items():
                watts = c["ic_loss_by_ref"].get(r, 0.0)
                if bname in block_group_rth:
                    rth_local = float(lim["rth_jc"]) + float(lim.get("rth_cs") or 0.0) if lim.get("rth_jc") is not None else rth_eff * 0.25
                    t_island = t_air + group_watts[bname] * block_group_rth[bname]
                    nxt = t_island + watts * rth_local
                else:
                    nxt = t_air + watts * rth_eff
                new_tj[r] = nxt
                max_step = max(max_step, abs(nxt - tj[r]))
                if nxt > 300.0:
                    runaway_refs.add(r)
            tj = new_tj
            if runaway_refs:
                break
            if max_step < 0.05:
                converged = True
                break

        if runaway_refs or not converged:
            culprits = sorted(runaway_refs) if runaway_refs else sorted(tj, key=lambda r: -tj[r])[:3]
            for r in culprits:
                if r in burnt:
                    continue
                burnt.add(r)
                bname, lim, _ = thermal_refs[r]
                add("VIOLATION", bname, "thermal-runaway",
                    f"{r}: electro-thermal loop diverged (T_J -> {tj[r]:.0f} C, positive R_DS(on) feedback runaway; limit {lim['tj_max']:g} C)")
        elif last_sol is not None:
            for r, (bname, lim, _) in thermal_refs.items():
                watts = last_sol["ic_loss_by_ref"].get(r, 0.0)
                prev = worst_tj.get(r)
                if prev is None or tj[r] > prev[0]:
                    worst_tj[r] = (tj[r], watts, t_air)

    g.junctions = worst_tj
    if enc_rth > 0 and worst_tj:
        max_air = max(v[2] for v in worst_tj.values())
        add("INFO", "board", "enclosure-temp", f"enclosure internal air rises from {ta_max:g} C to {max_air:.1f} C ({enc_rth:g} C/W)")

    g.assume("rth-ja-test-board", "R_thJA is a datasheet test-board figure; real PCB copper area changes junction temperature")
    for r, (tj_val, watts, t_air) in sorted(worst_tj.items()):
        if r in burnt:
            continue
        bname, lim, rth_eff = thermal_refs[r]
        tj_max = float(lim["tj_max"])
        if tj_val > tj_max:
            add("VIOLATION", bname, "over-temperature",
                f"{r}: coupled T_J={tj_val:.1f} C > T_J,max {tj_max:g} C ({watts:.2f} W at {t_air:.1f} C air, R_th={rth_eff:g} C/W)")
        elif tj_val > tj_max - 25.0:
            add("REVIEW", bname, "thermal-tight",
                f"{r}: coupled T_J={tj_val:.1f} C within 25 C of {tj_max:g} C ({watts:.2f} W at {t_air:.1f} C air)")
        else:
            add("INFO", bname, "thermal-ok",
                f"{r}: coupled T_J={tj_val:.1f} C <= {tj_max:g} C ({watts:.2f} W at {t_air:.1f} C air)")

    return _summarize("c6_electro_thermal", "C6 Coupled Electro-Thermal Network", findings,
                      f"{len(thermal_refs)} semiconductor thermal nodes solved (coupled R_DS(T_J))")
