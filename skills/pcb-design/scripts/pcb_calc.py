#!/usr/bin/env python3
"""15-command deterministic PCB physics, EMC, safety, PDN, SI & reliability calculator.

Uses Python 3.10+ standard library only.
Rejects invalid/non-physical inputs with an ERROR message and exit code 2 (no tracebacks).
"""
from __future__ import annotations

import argparse
import math
import sys

MIL_MM = 0.0254
SQMIL_MM2 = MIL_MM * MIL_MM
RHO_CU_20 = 1.724e-8   # ohm*m
ALPHA_CU = 0.00393     # 1/C
C_LIGHT = 2.99792458e8  # m/s

# IPC-2221B Table 6-1 metric values (superseded by IPC-2221C, 2023-12; verify against current edition).
# V_pk -> B1 internal, B2 external uncoated <=3050 m, B3 external uncoated >3050 m, B4 polymer coated [mm].
IPC2221B_ROWS: list[tuple[float, float, float, float, float]] = [
    (15.0, 0.05, 0.10, 0.10, 0.05),
    (30.0, 0.05, 0.10, 0.10, 0.05),
    (50.0, 0.10, 0.60, 0.60, 0.13),
    (100.0, 0.10, 0.60, 1.50, 0.13),
    (150.0, 0.20, 0.60, 3.20, 0.40),
    (170.0, 0.20, 1.25, 3.20, 0.40),
    (250.0, 0.20, 1.25, 6.40, 0.40),
    (300.0, 0.20, 1.25, 12.50, 0.40),
    (500.0, 0.25, 2.50, 12.50, 0.80),
]

# IEC 60664-1:2007 Table F.4 (2020 edition moved creepage to Table F.5 & altitude to Table F.10).
# Basic insulation creepage, general material, mm; V_rms/DC -> I, II, IIIa/IIIb.
# Pre-screening reference only; purchase and verify the current edition for formal certification.
IEC60664_CREEPAGE_PD2: list[tuple[float, float, float, float]] = [
    (50.0, 0.60, 0.85, 1.20),
    (63.0, 0.63, 0.90, 1.25),
    (80.0, 0.67, 0.95, 1.30),
    (100.0, 0.71, 1.00, 1.40),
    (125.0, 0.75, 1.05, 1.50),
    (160.0, 0.80, 1.10, 1.60),
    (200.0, 1.00, 1.40, 2.00),
    (250.0, 1.25, 1.80, 2.50),
    (320.0, 1.60, 2.20, 3.20),
    (400.0, 2.00, 2.80, 4.00),
    (500.0, 2.50, 3.60, 5.00),
    (630.0, 3.20, 4.50, 6.30),
    (800.0, 4.00, 5.60, 8.00),
    (1000.0, 5.00, 7.10, 10.00),
]

IEC60664_CREEPAGE_PD3: list[tuple[float, float, float, float]] = [
    (50.0, 1.50, 1.70, 1.90),
    (63.0, 1.60, 1.80, 2.00),
    (80.0, 1.70, 1.90, 2.10),
    (100.0, 1.80, 2.00, 2.20),
    (125.0, 1.90, 2.10, 2.40),
    (160.0, 2.00, 2.20, 2.50),
    (200.0, 2.50, 2.80, 3.20),
    (250.0, 3.20, 3.60, 4.00),
    (320.0, 4.00, 4.50, 5.00),
    (400.0, 5.00, 5.60, 6.30),
    (500.0, 6.30, 7.10, 8.00),
    (630.0, 8.00, 9.00, 10.00),
    (800.0, 10.00, 11.00, 12.50),
    (1000.0, 12.50, 14.00, 16.00),
]

# IEC 60664-1 Table F.2 (inhomogeneous / Case A, <=2000 m, mm): (U_imp_kV, PD1_mm, PD2_mm, PD3_mm)
IEC60664_CLEARANCE_STEPS: list[tuple[float, float, float, float]] = [
    (0.33, 0.01, 0.20, 0.80),
    (0.50, 0.04, 0.20, 0.80),
    (0.80, 0.10, 0.20, 0.80),
    (1.50, 0.50, 0.50, 0.80),
    (2.50, 1.50, 1.50, 1.50),
    (4.00, 3.00, 3.00, 3.00),
    (6.00, 5.50, 5.50, 5.50),
    (8.00, 8.00, 8.00, 8.00),
    (12.00, 14.00, 14.00, 14.00),
]

# IEC 60664-1 Table A.2 (altitude factor — applied to CLEARANCE only!)
ALTITUDE_FACTORS: list[tuple[float, float]] = [
    (2000.0, 1.00),
    (3000.0, 1.14),
    (4000.0, 1.29),
    (5000.0, 1.48),
]


def _fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(2)


def _require_pos(val: float, name: str) -> None:
    if not math.isfinite(val) or val <= 0.0:
        _fail(f"{name} must be positive and finite (got: {val}).")


def _require_nonneg(val: float, name: str) -> None:
    if not math.isfinite(val) or val < 0.0:
        _fail(f"{name} must be non-negative and finite (got: {val}).")


def _require_temp(val: float, name: str) -> None:
    if not math.isfinite(val) or val < -273.15 or val > 1000.0:
        _fail(f"{name} is outside physical range (-273.15..1000 C; got: {val}).")


SLOT_MIN_MM: dict[int, float] = {1: 0.25, 2: 1.0, 3: 1.5}


def copper_rho(temp_c: float) -> float:
    return RHO_CU_20 * (1.0 + ALPHA_CU * (temp_c - 20.0))


def ipc2221_current(area_mil2: float, dt_c: float, k: float) -> float:
    return k * (dt_c ** 0.44) * (area_mil2 ** 0.725)


def fcc_class_b_3m_limit_dbuv(freq_mhz: float) -> float | None:
    if freq_mhz < 30.0:
        return None
    if freq_mhz <= 88.0:
        return 40.0
    if freq_mhz <= 216.0:
        return 43.5
    if freq_mhz <= 960.0:
        return 46.0
    return 54.0


def cispr32_class_b_3m_limit_dbuv(freq_mhz: float) -> float | None:
    if freq_mhz < 30.0 or freq_mhz > 1000.0:
        return None
    if freq_mhz <= 230.0:
        return 40.0
    return 47.0


def _interp_creepage(rows: list[tuple[float, float, float, float]], v_rms: float, col: int) -> float:
    if v_rms <= rows[0][0]:
        return rows[0][col]
    for idx in range(1, len(rows)):
        v0, v1 = rows[idx - 1][0], rows[idx][0]
        if v_rms <= v1:
            y0, y1 = rows[idx - 1][col], rows[idx][col]
            raw = y0 + (y1 - y0) * ((v_rms - v0) / (v1 - v0))
            return math.ceil(raw * 10.0 - 1e-12) / 10.0
    _fail(
        f"This pre-screen covers IEC 60664-1 creepage up to 1000 V RMS (got: {v_rms:g} V); "
        "consult the standard table directly above 1000 V."
    )
    return 0.0  # pragma: no cover


def _altitude_factor(alt_m: float) -> float:
    if alt_m <= 2000.0:
        return 1.00
    for idx in range(1, len(ALTITUDE_FACTORS)):
        a0, f0 = ALTITUDE_FACTORS[idx - 1]
        a1, f1 = ALTITUDE_FACTORS[idx]
        if alt_m <= a1:
            return f0 + (f1 - f0) * ((alt_m - a0) / (a1 - a0))
    _fail(f"IEC 60664-1 Table A.2 upper limit of 5000 m exceeded (got: {alt_m:g} m).")
    return 1.0  # pragma: no cover


def _ipc2221b_spacing(v_peak: float) -> tuple[float, float, float, float]:
    for vmax, b1, b2, b3, b4 in IPC2221B_ROWS:
        if v_peak <= vmax:
            return b1, b2, b3, b4
    dv = v_peak - 500.0
    return 0.25 + 0.0025 * dv, 2.50 + 0.0050 * dv, 12.50 + 0.025 * dv, 0.80 + 0.00305 * dv


def cmd_via(args: argparse.Namespace) -> int:
    _require_pos(args.drill, "--drill")
    _require_pos(args.plating_um, "--plating-um")
    _require_pos(args.dt, "--dt")
    _require_pos(args.current, "--current")
    _require_pos(args.thickness_mm, "--thickness-mm")
    _require_pos(args.safety, "--safety")
    _require_temp(args.temp_c, "--temp-c")
    rho = copper_rho(args.temp_c)
    if rho <= 0:
        _fail(f"--temp-c outside physical range ({args.temp_c} C).")

    t_mm = args.plating_um / 1000.0
    if args.hole_type == "drilled":
        if args.drill <= t_mm:
            _fail(f"--drill ({args.drill} mm) must exceed plating thickness ({t_mm:.3f} mm) for --hole-type drilled.")
        area_mm2 = math.pi * (args.drill - t_mm) * t_mm
    else:
        area_mm2 = math.pi * (args.drill + t_mm) * t_mm
    area_mil2 = area_mm2 / SQMIL_MM2
    i_cons = ipc2221_current(area_mil2, args.dt, 0.024)
    i_ext = ipc2221_current(area_mil2, args.dt, 0.048)
    r_ohm = rho * (args.thickness_mm * 1e-3) / (area_mm2 * 1e-6)
    min_vias = math.ceil(args.current / i_cons)
    rec_vias = math.ceil((args.current * args.safety) / i_cons)

    print(
        f"Via {args.hole_type}={args.drill:.3f} mm | plating={args.plating_um:.1f} um | "
        f"thickness={args.thickness_mm:.2f} mm | dT={args.dt:.1f} C"
    )
    print(f"Copper barrel area  : {area_mm2:.5f} mm^2 ({area_mil2:.2f} sq mil)")
    print(f"Single-via R        : {r_ohm * 1e3:.3f} mOhm (@{args.temp_c:.0f} C)")
    print(f"Single-via I (k=0.024 conservative): {i_cons:.2f} A")
    print(f"Single-via I (k=0.048 reference)   : {i_ext:.2f} A")
    print(f"Min vias for {args.current:.2f} A        : {min_vias} vias")
    print(f"With {args.safety:.2f}x safety margin    : {rec_vias} vias")
    if rec_vias > 1:
        r_par = r_ohm / rec_vias
        print(
            f"Parallel {rec_vias} vias eq. R     : {r_par * 1e3:.3f} mOhm | "
            f"loss: {(args.current ** 2) * r_par * 1e3:.1f} mW"
        )
    print("Note: Embedded inside FR-4; use conservative k=0.024 for design sizing.")
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    _require_pos(args.width_mm, "--width-mm")
    _require_pos(args.oz, "--oz")
    _require_pos(args.length_mm, "--length-mm")
    _require_nonneg(args.current, "--current")
    _require_pos(args.safety, "--safety")
    _require_temp(args.temp_c, "--temp-c")
    rho = copper_rho(args.temp_c)
    if rho <= 0:
        _fail(f"--temp-c outside physical range ({args.temp_c} C).")

    t_mm = args.oz * 0.0348
    area_mm2 = args.width_mm * t_mm
    area_mil2 = area_mm2 / SQMIL_MM2
    r_ohm = rho * (args.length_mm * 1e-3) / (area_mm2 * 1e-6)
    v_mv = args.current * r_ohm * 1e3
    p_mw = (args.current ** 2) * r_ohm * 1e3
    k = 0.048 if args.layer == "outer" else 0.024

    print(
        f"Trace w={args.width_mm:.3f} mm | copper={args.oz:.2f} oz ({t_mm*1000:.1f} um) | "
        f"length={args.length_mm:.1f} mm | layer={args.layer} | T={args.temp_c:.0f} C | target margin>={args.safety:.2f}x"
    )
    print(f"Cross-section   : {area_mm2:.5f} mm^2 ({area_mil2:.1f} sq mil)")
    print(f"Resistance      : {r_ohm * 1e3:.2f} mOhm")
    print(f"Drop @ {args.current:.2f} A  : {v_mv:.2f} mV | power loss: {p_mw:.1f} mW")
    print(
        "IPC-2221 curve (inner layer conservative)"
        if args.layer == "inner"
        else "IPC-2221 curve (outer layer; optimistic without adjacent plane):"
    )
    for dt_c in (10.0, 20.0, 40.0):
        imax = ipc2221_current(area_mil2, dt_c, k)
        if args.current == 0.0:
            margin_s, flag = "inf", "PASS"
        else:
            margin = imax / args.current
            margin_s = f"{margin:.2f}x"
            if args.current > imax:
                flag = "EXCEEDED"
            elif margin < args.safety:
                flag = f"LOW MARGIN (<{args.safety:.2f}x)"
            else:
                flag = "PASS"
        print(f"  dT={dt_c:2.0f} C max: {imax:.2f} A | margin {margin_s:>6s} [{flag}]")
    if args.over_plane:
        print(
            "IPC-2152 note   : Adjacent solid GND plane acts as a heatsink; real capacity is typically "
            "higher than isolated IPC-2221 (depends on plane area and dielectric spacing)."
        )
    elif args.layer == "outer":
        print(
            "No-plane notice : Without an adjacent plane, IPC-2152 outer-layer ampacity can be lower than this curve; "
            "confirm with an IPC-2152 nomogram or use --layer inner as conservative baseline."
        )
    print("Warning         : Nominal width is insufficient alone; check narrow copper necks and via counts too.")
    return 0


def cmd_kelvin(args: argparse.Namespace) -> int:
    _require_pos(args.shunt_mohm, "--shunt-mohm")
    _require_nonneg(args.shared_trace_mohm, "--shared-trace-mohm")
    _require_pos(args.limit_a, "--limit-a")
    total = args.shunt_mohm + args.shared_trace_mohm
    i_actual = args.limit_a * args.shunt_mohm / total
    err_pct = (i_actual - args.limit_a) / args.limit_a * 100.0
    print(
        f"Shunt R_s={args.shunt_mohm:.2f} mOhm | shared R={args.shared_trace_mohm:.2f} mOhm | "
        f"target trip={args.limit_a:.2f} A"
    )
    print(f"Actual trip current: {i_actual:.2f} A (error: {err_pct:+.1f}%)")
    if abs(err_pct) > 5.0:
        print("WARNING: Error exceeds 5% -- dedicated Kelvin sense routing is required!")
    else:
        print("OK: Error is within 5%.")
    return 0


def _print_emc_line(label: str, e_vm: float, limit_dbuv: float | None, freq_mhz: float, standard: str) -> None:
    if e_vm <= 0:
        print(f"{label:22s}: 0 V/m")
        return
    dbuv = 20.0 * math.log10(e_vm * 1e6)
    if limit_dbuv is None:
        if freq_mhz < 30.0:
            extra = (
                "Below 30 MHz: no radiated limit here; evaluate CISPR 32 Class B conducted "
                "(0.15-0.5 MHz QP 66->56/AVG 56->46, 0.5-5 MHz 56/46, 5-30 MHz 60/50 dBuV) "
                "and IEC 61000-4-x immunity separately"
            )
        elif standard == "cispr32-b":
            extra = "Above 1 GHz: use CISPR 32 1-6 GHz average/peak table"
        else:
            extra = "Limit undefined"
        print(f"{label:22s}: {e_vm:.3e} V/m ({dbuv:.1f} dBuV/m) [{extra}]")
        return
    margin = limit_dbuv - dbuv
    verdict = "PASS" if dbuv <= limit_dbuv else "EXCEEDED"
    print(
        f"{label:22s}: {e_vm:.3e} V/m ({dbuv:.1f} dBuV/m) | "
        f"limit {limit_dbuv:.1f} dBuV/m | margin {margin:+.1f} dB [{verdict}]"
    )


def cmd_emc(args: argparse.Namespace) -> int:
    _require_pos(args.freq_mhz, "--freq-mhz")
    _require_nonneg(args.loop_cm2, "--loop-cm2")
    _require_nonneg(args.current_ma, "--current-ma")
    _require_nonneg(args.cable_m, "--cable-m")
    _require_nonneg(args.icm_ua, "--icm-ua")
    _require_pos(args.dist_m, "--dist-m")

    f_hz = args.freq_mhz * 1e6
    a_m2 = args.loop_cm2 * 1e-4
    i_dm = args.current_ma * 1e-3
    i_cm = args.icm_ua * 1e-6
    r_m = args.dist_m

    e_dm = 2.632e-14 * (f_hz ** 2) * a_m2 * i_dm / r_m
    e_cm = 1.257e-6 * f_hz * args.cable_m * i_cm / r_m

    if args.standard == "cispr32-b":
        base_lim = cispr32_class_b_3m_limit_dbuv(args.freq_mhz)
        std_label = "CISPR 32 / EN 55032 Class B"
    else:
        base_lim = fcc_class_b_3m_limit_dbuv(args.freq_mhz)
        std_label = "FCC Class B"
    lim = None if base_lim is None else base_lim + 20.0 * math.log10(3.0 / r_m)
    if lim is not None and args.standard == "cispr32-b" and math.isclose(r_m, 10.0, rel_tol=0.01):
        lim = 30.0 if args.freq_mhz <= 230.0 else 37.0  # official 10 m limit

    print(
        f"Ott EMC pre-screen ({std_label}) | f={args.freq_mhz:.1f} MHz | r={r_m:.1f} m | "
        f"A={args.loop_cm2:.2f} cm^2 ({a_m2:.2e} m^2) | I_DM={args.current_ma:.1f} mA | "
        f"L={args.cable_m:.2f} m | I_CM={args.icm_ua:.1f} uA"
    )
    _print_emc_line("Differential mode", e_dm, lim, args.freq_mhz, args.standard)
    if args.cable_m > 0 and args.icm_ua > 0:
        _print_emc_line("Common mode (cable)", e_cm, lim, args.freq_mhz, args.standard)
        lam4 = C_LIGHT / (4.0 * f_hz)
        if args.cable_m > lam4:
            e_cm_clamped = 1.257e-6 * f_hz * lam4 * i_cm / r_m
            dbuv_clamped = 20.0 * math.log10(e_cm_clamped * 1e6)
            print(
                f"  WARNING: cable_m ({args.cable_m:.2f} m) > lambda/4 ({lam4:.2f} m) -- "
                f"short-antenna formula overestimates; lambda/4-clamped E_CM = {dbuv_clamped:.1f} dBuV/m"
            )
    else:
        print("Common mode (cable)   : not evaluated (cable_m=0 or icm_ua=0)")
    if args.standard == "cispr32-b" and math.isclose(r_m, 10.0, rel_tol=0.01):
        print("CISPR 32 10 m note    : Official 10 m limits are 30 dBuV/m (30-230 MHz) and 37 dBuV/m (230-1000 MHz).")
    print("Scaling: Area 2x -> +6 dB | Freq 2x -> +12 dB (DM) | Current 2x -> +6 dB.")
    print("Note: Analytical pre-screen only; does not replace accredited chamber or IEC 61000-4-x testing.")
    return 0


def cmd_divider(args: argparse.Namespace) -> int:
    _require_pos(args.r1, "--r1")
    _require_pos(args.r2, "--r2")
    _require_nonneg(args.r_tol, "--r-tol")
    _require_nonneg(args.vref_tol, "--vref-tol")
    if args.r_tol >= 1.0 or args.vref_tol >= 1.0:
        _fail("Tolerances must be fractions (e.g. 0.01 = 1%) and < 1.0.")

    r1_vals = [args.r1 * (1.0 - args.r_tol), args.r1, args.r1 * (1.0 + args.r_tol)]
    r2_vals = [args.r2 * (1.0 - args.r_tol), args.r2, args.r2 * (1.0 + args.r_tol)]
    if args.mode == "buck":
        _require_pos(args.vref, "--vref")
        v_nom = args.vref * (1.0 + args.r1 / args.r2)
        v_vals = [args.vref * (1.0 - args.vref_tol), args.vref * (1.0 + args.vref_tol)]
        corners = [
            v * (1.0 + r1 / r2)
            for v in v_vals
            for r1 in (r1_vals[0], r1_vals[2])
            for r2 in (r2_vals[0], r2_vals[2])
        ]
        print(
            f"Buck feedback | R1={args.r1:g} ohm | R2={args.r2:g} ohm | "
            f"R_tol=+/-{args.r_tol*100:.2f}% | Vref={args.vref:g} V (+/-{args.vref_tol*100:.2f}%)"
        )
    else:
        _require_pos(args.vin, "--vin")
        v_nom = args.vin * args.r2 / (args.r1 + args.r2)
        v_vals = [args.vin * (1.0 - args.vref_tol), args.vin * (1.0 + args.vref_tol)]
        corners = [
            v * r2 / (r1 + r2)
            for v in v_vals
            for r1 in (r1_vals[0], r1_vals[2])
            for r2 in (r2_vals[0], r2_vals[2])
        ]
        print(
            f"Voltage divider | R1={args.r1:g} ohm | R2={args.r2:g} ohm | "
            f"R_tol=+/-{args.r_tol*100:.2f}% | Vin={args.vin:g} V (+/-{args.vref_tol*100:.2f}%)"
        )
    v_min, v_max = min(corners), max(corners)
    spread_pct = max(abs(v_max - v_nom), abs(v_nom - v_min)) / v_nom * 100.0
    print(f"Nominal : {v_nom:.4f} V")
    print(f"Min/Max : {v_min:.4f} V .. {v_max:.4f} V (worst-case spread: +/-{spread_pct:.2f}%)")
    return 0


def cmd_crystal(args: argparse.Namespace) -> int:
    # Validate every input before printing anything.
    _require_pos(args.cl_pf, "--cl-pf")
    _require_nonneg(args.cstray_pf, "--cstray-pf")
    _require_pos(args.esr_ohm, "--esr-ohm")
    _require_pos(args.gm_ma_v, "--gm-ma-v")
    _require_pos(args.freq_mhz, "--freq-mhz")
    _require_nonneg(args.c0_pf, "--c0-pf")
    if args.vpp is not None:
        _require_pos(args.vpp, "--vpp")
        _require_nonneg(args.cprobe_pf, "--cprobe-pf")
    if args.dl_max_uw is not None:
        _require_pos(args.dl_max_uw, "--dl-max-uw")

    cl_ext = 2.0 * (args.cl_pf - args.cstray_pf)
    if cl_ext <= 0.0:
        _fail(
            f"C_L ({args.cl_pf:g} pF) <= C_stray ({args.cstray_pf:g} pF): non-physical load capacitor "
            f"({cl_ext:.2f} pF)! Select a higher-CL crystal or reduce stray capacitance."
        )

    f_hz = args.freq_mhz * 1e6
    omega = 2.0 * math.pi * f_hz
    c_tot = (args.c0_pf + args.cl_pf) * 1e-12
    gm_crit_ma_v = 4.0 * args.esr_ohm * (omega ** 2) * (c_tot ** 2) * 1e3
    gain_margin = args.gm_ma_v / gm_crit_ma_v
    threshold = 5.0  # ST AN2867 §3.4: gm/gm_crit >= 5
    verdict = "PASS" if gain_margin >= threshold else "FAIL"

    print(
        f"Crystal ({args.type.upper()}, ST AN2867) | f={args.freq_mhz:g} MHz | "
        f"CL={args.cl_pf:g} pF | Cs={args.cstray_pf:g} pF | C0={args.c0_pf:g} pF | ESR={args.esr_ohm:g} ohm"
    )
    print(f"Load caps (C_L1=C_L2)       : {cl_ext:.2f} pF")
    print(f"g_m,crit                    : {gm_crit_ma_v:.3f} mA/V | MCU g_m={args.gm_ma_v:.3f} mA/V")
    print(f"Gain margin (GM)            : {gain_margin:.2f}x (threshold >= {threshold:.1f}x) [{verdict}]")
    if args.vpp is not None:
        # Since C_L = C_L1/2 + Cs, true pin capacitance is C_L1 + 2*Cs = 2*C_L.
        # This is more conservative than AN2867 §3.5.2's C_L1 + Cs/2 text.
        c_dl_pf = 2.0 * args.cl_pf + args.cprobe_pf
        c_dl_f = c_dl_pf * 1e-12
        dl_w = 0.5 * args.esr_ohm * ((math.pi * f_hz * c_dl_f * args.vpp) ** 2)
        dl_uw = dl_w * 1e6
        if args.dl_max_uw is not None:
            dl_flag = "PASS" if dl_uw <= args.dl_max_uw else "EXCEEDED (add R_ext)"
            print(
                f"Drive level (DL, conservative, C_tip={c_dl_pf:.2f} pF, Vpp={args.vpp:g} V): "
                f"{dl_uw:.1f} uW | limit {args.dl_max_uw:g} uW [{dl_flag}]"
            )
        else:
            print(
                f"Drive level (DL, conservative, C_tip={c_dl_pf:.2f} pF, Vpp={args.vpp:g} V): "
                f"{dl_uw:.1f} uW"
            )
    if verdict == "FAIL":
        print("Hint: Choose lower ESR or lower CL crystal; verify whether series R_ext adds unnecessary loss.")
    return 0


def cmd_stub(args: argparse.Namespace) -> int:
    _require_pos(args.stub_mm, "--stub-mm")
    _require_pos(args.dk, "--dk")

    f_res_ghz = C_LIGHT / (4.0 * (args.stub_mm * 1e-3) * math.sqrt(args.dk)) / 1e9
    clean_ghz = 0.5 * f_res_ghz
    print(f"Via stub={args.stub_mm:.2f} mm | Dk_eff={args.dk:.2f}")
    print(f"Quarter-wave resonance (f_res): {f_res_ghz:.2f} GHz")
    print(f"Conservative clean BW (0.5x)  : {clean_ghz:.2f} GHz")
    # Bogatin screening rule: stub[mil] < 300 / rate[Gbps].
    for gbps, nyq in ((5, 2.5), (10, 5.0), (25, 12.5)):
        max_mm = 300.0 / gbps * MIL_MM
        verdict = "OK" if nyq <= clean_ghz and args.stub_mm <= max_mm else "SHORTEN / BACK-DRILL"
        print(f"  {gbps:2d} Gbps NRZ (Nyquist {nyq:4.1f} GHz, max {max_mm:.2f} mm): [{verdict}]")
    return 0


def cmd_snubber(args: argparse.Namespace) -> int:
    _require_pos(args.f0_mhz, "--f0-mhz")
    _require_pos(args.ctest_pf, "--ctest-pf")
    _require_pos(args.vbus, "--vbus")
    _require_pos(args.fsw_khz, "--fsw-khz")

    cp_f = (args.ctest_pf / 3.0) * 1e-12
    f0_hz = args.f0_mhz * 1e6
    lp_h = 1.0 / (((2.0 * math.pi * f0_hz) ** 2) * cp_f)
    z0_ohm = math.sqrt(lp_h / cp_f)
    c_snub_low_pf = 3.0 * (cp_f * 1e12)
    c_snub_mid_f = 3.5 * cp_f
    c_snub_high_pf = 4.0 * (cp_f * 1e12)
    p_w = c_snub_mid_f * (args.vbus ** 2) * (args.fsw_khz * 1e3)

    print(
        f"Empirical RC snubber (f0/2 method) | f0={args.f0_mhz:g} MHz | "
        f"C_test={args.ctest_pf:g} pF | Vbus={args.vbus:g} V | fsw={args.fsw_khz:g} kHz"
    )
    print(f"Parasitic C_p            : {cp_f * 1e12:.1f} pF")
    print(f"Parasitic L_p            : {lp_h * 1e9:.1f} nH")
    print(f"Characteristic Z0 (R_snb): {z0_ohm:.2f} ohm")
    print(f"Recommended C_snub (3-4x): {c_snub_low_pf:.0f} .. {c_snub_high_pf:.0f} pF (mid: {c_snub_mid_f * 1e12:.0f} pF)")
    print(f"Resistor loss (mid C)    : {p_w * 1e3:.1f} mW ({p_w:.3f} W) -> use >= {2.0 * p_w:.2f} W pulse-rated resistor.")
    return 0


def cmd_reliability(args: argparse.Namespace) -> int:
    has_cap = args.l0_hours is not None or args.t_op_c is not None
    has_tj = args.t_top_c is not None or args.psi_jt is not None or args.power_w is not None
    if not has_cap and not has_tj:
        _fail("Provide at least one group: (--l0-hours and --t-op-c) or (--t-top-c, --psi-jt, and --power-w).")

    if has_cap:
        if args.l0_hours is None or args.t_op_c is None:
            _fail("Arrhenius lifetime requires both --l0-hours and --t-op-c.")
        _require_pos(args.l0_hours, "--l0-hours")
        _require_temp(args.t0_c, "--t0-c")
        _require_temp(args.t_op_c, "--t-op-c")
        exp = (args.t0_c - args.t_op_c) / 10.0
        if abs(exp) > 100.0:
            _fail(
                f"Temperature delta exceeds Arrhenius 10 C model scope "
                f"(T0={args.t0_c:g} C, T_op={args.t_op_c:g} C)."
            )
        l_h = args.l0_hours * (2.0 ** exp)
        l_yr = l_h / 8760.0
        print(f"Electrolytic Arrhenius 10 C | L0={args.l0_hours:g} h @{args.t0_c:g} C | T_op={args.t_op_c:g} C")
        print(f"Estimated life: {l_h:.0f} hours ({l_yr:.2f} years)")
        if args.t_op_c > args.t0_c:
            print("WARNING: T_op > T0! Rated temperature exceeded -- rapid electrolyte dry-out.")

    if has_tj:
        if args.t_top_c is None or args.psi_jt is None or args.power_w is None:
            _fail("Psi_JT calculation requires --t-top-c, --psi-jt, and --power-w together.")
        _require_temp(args.t_top_c, "--t-top-c")
        _require_nonneg(args.psi_jt, "--psi-jt")
        _require_nonneg(args.power_w, "--power-w")
        _require_temp(args.tj_max_c, "--tj-max-c")
        _require_pos(args.derate, "--derate")
        if args.derate > 1.0:
            _fail("--derate must be in (0, 1.0] (e.g. 0.8).")
        tj = args.t_top_c + args.psi_jt * args.power_w
        t_target = args.derate * args.tj_max_c
        margin = args.tj_max_c - tj
        if tj > args.tj_max_c:
            flag = "EXCEEDED"
        elif tj > t_target:
            flag = "WARNING (above derated target)"
        else:
            flag = "OK"
        print(f"Psi_JT junction estimate | T_top={args.t_top_c:g} C | Psi_JT={args.psi_jt:g} C/W | P_D={args.power_w:g} W")
        print(
            f"Estimated T_J : {tj:.1f} C | T_J,max={args.tj_max_c:g} C (margin {margin:+.1f} C) | "
            f"target {t_target:.1f} C [{flag}]"
        )
    return 0


def cmd_creepage(args: argparse.Namespace) -> int:
    # Validate everything before printing.
    _require_pos(args.v_rms, "--v-rms")
    _require_nonneg(args.altitude_m, "--altitude-m")
    if args.v_peak is not None:
        v_peak = args.v_peak
    elif args.dc:
        v_peak = args.v_rms
    else:
        v_peak = args.v_rms * math.sqrt(2.0)
    _require_pos(v_peak, "--v-peak")
    if args.u_imp_kv is not None:
        _require_pos(args.u_imp_kv, "--u-imp-kv")
    if args.slot_mm is not None:
        _require_pos(args.slot_mm, "--slot-mm")

    if v_peak < args.v_rms:
        _fail(f"--v-peak ({v_peak:g} V) cannot be lower than RMS/DC voltage ({args.v_rms:g} V).")
    if args.u_imp_kv is not None and args.u_imp_kv * 1000.0 < v_peak:
        _fail(f"--u-imp-kv ({args.u_imp_kv:g} kV) cannot be lower than working peak voltage ({v_peak:.0f} V).")

    if args.v_rms > 1000.0:
        _fail(
            f"This pre-screen covers IEC 60664-1 creepage up to 1000 V RMS "
            f"(got: {args.v_rms:g} V); consult the standard table directly above 1000 V."
        )
    k_alt = _altitude_factor(args.altitude_m)

    cl_idx: int | None = None
    step_note = ""
    if args.u_imp_kv is not None:
        if args.u_imp_kv > IEC60664_CLEARANCE_STEPS[-1][0]:
            _fail(
                f"IEC 60664-1 Table F.2 upper limit of {IEC60664_CLEARANCE_STEPS[-1][0]:g} kV exceeded "
                f"(got: {args.u_imp_kv:g} kV)."
            )
        for i, (u_step, _, _, _) in enumerate(IEC60664_CLEARANCE_STEPS):
            if args.u_imp_kv <= u_step:
                cl_idx = i
                break
        assert cl_idx is not None
        if args.insulation == "reinforced":
            if cl_idx + 1 >= len(IEC60664_CLEARANCE_STEPS):
                _fail(
                    "IEC 60664-1 Table F.2 has no reinforced step above 12 kV; "
                    "consult higher-voltage standard tables."
                )
            cl_idx += 1
            step_note = f" (reinforced: next step {IEC60664_CLEARANCE_STEPS[cl_idx][0]:g} kV)"

    base_cr: float | None = None
    cti_col = {"I": 1, "II": 2, "IIIa": 3, "IIIb": 3}[args.cti_group]
    if args.pd != 1:
        rows = IEC60664_CREEPAGE_PD2 if args.pd == 2 else IEC60664_CREEPAGE_PD3
        base_cr = _interp_creepage(rows, args.v_rms, cti_col)

    b1, b2, b3, b4 = _ipc2221b_spacing(v_peak)
    kind_lbl = "DC" if args.dc else "RMS/AC"

    print(
        f"Creepage/Clearance pre-screen ({kind_lbl}) | V_rms/dc={args.v_rms:g} V | V_pk={v_peak:.1f} V | "
        f"PD={args.pd} | CTI={args.cti_group} | insulation={args.insulation} | altitude={args.altitude_m:g} m"
    )
    if args.altitude_m > 3050.0:
        print(f"IPC-2221B Table 6-1 (V_pk; verify IPC-2221C): B1(int)={b1:.2f} mm | B3(ext uncoated >3050m)={b3:.2f} mm | B4(coated)={b4:.2f} mm")
    else:
        print(f"IPC-2221B Table 6-1 (V_pk; verify IPC-2221C): B1(int)={b1:.2f} mm | B2(ext uncoated <=3050m)={b2:.2f} mm | B4(coated)={b4:.2f} mm")

    iec_clearance: float | None = None
    if cl_idx is not None:
        base_cl = IEC60664_CLEARANCE_STEPS[cl_idx][args.pd]
        iec_clearance = base_cl * k_alt
        print(
            f"IEC 60664-1:2007 Clearance (F.2/A.2; 2020: F.10 alt): {base_cl:.2f} mm x {k_alt:.2f} = {iec_clearance:.2f} mm{step_note}"
        )
    else:
        print(f"IEC 60664-1:2007 Altitude factor (A.2; 2020: F.10, clearance only): {k_alt:.2f}x")

    if args.pd == 1:
        print("IEC 60664-1:2007 Creepage (F.4; 2020: F.5): use the standard table directly for PD1 (dry/clean micro-environment).")
    else:
        assert base_cr is not None
        mult = 2.0 if args.insulation == "reinforced" else 1.0
        creep = base_cr * mult
        if iec_clearance is not None and creep < iec_clearance:
            print(
                f"IEC 60664-1:2007 Creepage (F.4; 2020: F.5): {creep:.2f} mm < clearance {iec_clearance:.2f} mm "
                f"-> raised to AT LEAST {iec_clearance:.2f} mm."
            )
        else:
            print(
                f"IEC 60664-1:2007 Creepage (F.4; 2020: F.5): base {base_cr:.2f} mm x {mult:g} = {creep:.2f} mm "
                "(altitude factor NOT applied to creepage!)"
            )
        if args.pd == 3 and args.cti_group == "IIIb" and args.v_rms > 630.0:
            print("WARNING: CTI IIIb material is restricted/not recommended for PD3 >630 V RMS!")

    if args.slot_mm is not None:
        min_slot = SLOT_MIN_MM[args.pd]
        if args.slot_mm < min_slot:
            print(
                f"WARNING: Milled slot {args.slot_mm:.2f} mm < {min_slot:.2f} mm (PD{args.pd}) -- "
                "does NOT extend creepage per IEC 60664-1 (treated as bridged)!"
            )
        else:
            print(f"Milled slot {args.slot_mm:.2f} mm >= {min_slot:.2f} mm (PD{args.pd}): may count toward creepage contour.")

    print("Safety note: Pre-screening tool only; verify formal certification against the current IEC 62368-1 / 61800-5-1 edition.")
    return 0


def cmd_therm(args: argparse.Namespace) -> int:
    _require_pos(args.power_w, "--power-w")
    _require_temp(args.ta_c, "--ta-c")
    _require_nonneg(args.rth_jc, "--rth-jc")
    _require_nonneg(args.rth_cs, "--rth-cs")
    _require_nonneg(args.rth_sa, "--rth-sa")
    _require_temp(args.tj_max_c, "--tj-max-c")
    _require_pos(args.derate, "--derate")
    if args.derate > 1.0:
        _fail("--derate must be in (0, 1.0] (e.g. 0.8).")

    r_tot = args.rth_jc + args.rth_cs + args.rth_sa
    t_case = args.ta_c + args.power_w * (args.rth_cs + args.rth_sa)
    t_j = args.ta_c + args.power_w * r_tot
    t_target = args.derate * args.tj_max_c
    margin_abs = args.tj_max_c - t_j
    margin_tgt = t_target - t_j
    if r_tot == 0.0:
        p_max_s = "0.00 W (Ta exceeds target!)" if args.ta_c > t_target else "unlimited (Rth=0 and Ta<=target)"
    else:
        p_max_s = f"{max(0.0, (t_target - args.ta_c) / r_tot):.2f} W"
    if t_j > args.tj_max_c:
        flag = "EXCEEDED"
    elif t_j > t_target:
        flag = "WARNING (above derated target)"
    else:
        flag = "OK"

    print(
        f"Thermal R_theta | P={args.power_w:g} W | Ta={args.ta_c:g} C | "
        f"Rth={args.rth_jc:g}+{args.rth_cs:g}+{args.rth_sa:g}={r_tot:.2f} C/W"
    )
    print(f"Case temp (T_C)       : {t_case:.1f} C")
    print(
        f"Junction (T_J)        : {t_j:.1f} C | T_J,max={args.tj_max_c:g} C (margin {margin_abs:+.1f} C) | "
        f"target {t_target:.1f} C (margin {margin_tgt:+.1f} C) [{flag}]"
    )
    print(f"Max P_D below target  : {p_max_s}")
    return 0


def cmd_buck(args: argparse.Namespace) -> int:
    _require_pos(args.vin, "--vin")
    _require_pos(args.vout, "--vout")
    _require_pos(args.iout, "--iout")
    _require_pos(args.fsw_khz, "--fsw-khz")
    _require_pos(args.ripple_ratio, "--ripple-ratio")
    _require_pos(args.vripple_mv, "--vripple-mv")
    if args.vout >= args.vin:
        _fail("Buck converter requires --vout < --vin.")
    if args.ripple_ratio > 1.5:
        _fail("--ripple-ratio must be in (0, 1.5] (typical 0.2-0.4).")

    fsw = args.fsw_khz * 1e3
    duty = args.vout / args.vin
    di_l = args.ripple_ratio * args.iout
    l_h = args.vout * (1.0 - duty) / (fsw * di_l)
    i_pk = args.iout + di_l / 2.0
    i_sat_min = 1.3 * i_pk
    i_cin_rms = args.iout * math.sqrt(duty * (1.0 - duty) + duty * args.ripple_ratio ** 2 / 12.0)
    vrip = args.vripple_mv * 1e-3
    # Combined 50/50 ripple budget: dV_cap + dV_esr <= dV_target
    c_out_50 = di_l / (4.0 * fsw * vrip)
    esr_50 = (0.5 * vrip) / di_l

    print(
        f"Buck sizing | Vin={args.vin:g} V -> Vout={args.vout:g} V (D={duty:.3f}) | "
        f"Iout={args.iout:g} A | fsw={args.fsw_khz:g} kHz | ripple={args.ripple_ratio*100:.0f}%"
    )
    print(f"Inductor L (ideal min): {l_h * 1e6:.2f} uH | dI_L={di_l:.2f} A")
    print(f"Peak / I_sat target   : I_pk={i_pk:.2f} A -> recommend I_sat >= {i_sat_min:.2f} A (at T_max!)")
    print(f"Input C_in RMS current: {i_cin_rms:.2f} A_rms")
    print(
        f"Output 50/50 budget   : C_out >= {c_out_50 * 1e6:.1f} uF (dV_cap <= {args.vripple_mv*0.5:.1f} mV) "
        f"& ESR <= {esr_50 * 1e3:.1f} mOhm (dV_esr <= {args.vripple_mv*0.5:.1f} mV) -> total <= {args.vripple_mv:g} mV"
    )
    print("Note: Re-check effective C_out after MLCC DC-bias derating; target phase margin >= 45-60 deg.")
    return 0


def cmd_filter(args: argparse.Namespace) -> int:
    _require_pos(args.r_ohm, "--r-ohm")
    _require_pos(args.c_uf, "--c-uf")
    c_f = args.c_uf * 1e-6

    if args.mode == "rc":
        fc = 1.0 / (2.0 * math.pi * args.r_ohm * c_f)
        print(f"RC filter | R={args.r_ohm:g} ohm | C={args.c_uf:g} uF")
        print(f"Cutoff frequency (f_c): {fc:.2f} Hz ({fc/1e3:.3f} kHz)")
        return 0

    if args.l_uh is None:
        _fail("LC mode requires --l-uh.")
    _require_pos(args.l_uh, "--l-uh")
    has_mb = args.vin is not None or args.pin_w is not None
    if has_mb:
        if args.vin is None or args.pin_w is None:
            _fail("Middlebrook check requires both --vin and --pin-w.")
        _require_pos(args.vin, "--vin")
        _require_pos(args.pin_w, "--pin-w")

    l_h = args.l_uh * 1e-6
    f0 = 1.0 / (2.0 * math.pi * math.sqrt(l_h * c_f))
    z0 = math.sqrt(l_h / c_f)
    q = z0 / args.r_ohm
    a = (args.r_ohm / z0) ** 2  # 1 / Q^2
    z_res = z0 * math.sqrt(1.0 + q * q)
    u_pk = math.sqrt(1.0 + 2.0 * a) - a
    z_at_upk = z0 * math.sqrt((a + u_pk) / (((1.0 - u_pk) ** 2) + a * u_pk)) if u_pk > 0.0 else 0.0
    z_peak = max(args.r_ohm, z_res, z_at_upk)
    if args.r_ohm >= max(z_res, z_at_upk):
        pk_where = "DC (series R dominated)"
    elif z_at_upk >= z_res:
        pk_where = f"f_pk~{f0 * math.sqrt(u_pk)/1e3:.2f} kHz"
    else:
        pk_where = "f0 resonance"
    cd_uf = 4.0 * args.c_uf

    print(f"LC filter | L={args.l_uh:g} uH | C={args.c_uf:g} uF | R_series={args.r_ohm:g} ohm")
    print(f"Resonance f0  : {f0:.1f} Hz ({f0/1e3:.2f} kHz) | Z0={z0:.3f} ohm | Q={q:.2f}")
    print(
        f"Exact |Z_out| : at resonance {z_res:.3f} ohm | max peak {z_peak:.3f} ohm ({pk_where})"
    )
    risky = has_mb and z_peak >= 0.5 * (args.vin ** 2) / args.pin_w
    if q > 1.0 / math.sqrt(2.0):
        print(f"Resonant peaking ~ {20.0 * math.log10(q / math.sqrt(1.0 - 1.0 / (4.0 * q * q))):+.2f} dB")
    if q > 1.0 or risky:
        print(f"Middlebrook parallel damper recommendation: C_d ~ {cd_uf:g} uF + R_d ~ {z0:.2f} ohm")
    else:
        print("Q <= 1; no extra parallel RC damper needed, but verify series R DC loss and peak |Z_out|.")

    if has_mb:
        assert args.vin is not None and args.pin_w is not None
        z_in_smps = (args.vin ** 2) / args.pin_w
        ratio = z_in_smps / z_peak
        verdict = "PASS" if z_peak < 0.5 * z_in_smps else ("MARGINAL" if z_peak < z_in_smps else "OSCILLATION RISK")
        print(
            f"Middlebrook SMPS: |Z_in|={z_in_smps:.2f} ohm vs peak |Z_out|={z_peak:.2f} ohm "
            f"(ratio {ratio:.2f}x) [{verdict}]"
        )
    return 0


def cmd_skew(args: argparse.Namespace) -> int:
    _require_pos(args.dk_eff, "--dk-eff")
    if args.dk_eff < 1.0:
        _fail("--dk-eff must be >= 1.0.")
    if args.skew_ps is None and args.delta_mm is None:
        _fail("Provide at least one of --skew-ps or --delta-mm.")

    v_mm_ns = (C_LIGHT / math.sqrt(args.dk_eff)) * 1e-6  # m/s -> mm/ns
    t_pd_ps_mm = 1000.0 / v_mm_ns
    print(f"Trace propagation | Dk_eff={args.dk_eff:.2f} | v={v_mm_ns:.1f} mm/ns | t_pd={t_pd_ps_mm:.2f} ps/mm")
    if args.skew_ps is not None:
        _require_pos(args.skew_ps, "--skew-ps")
        max_dl = args.skew_ps / t_pd_ps_mm
        print(f"Allowed skew {args.skew_ps:g} ps -> max length delta (dL): {max_dl:.3f} mm")
    if args.delta_mm is not None:
        _require_pos(args.delta_mm, "--delta-mm")
        skew_ps = args.delta_mm * t_pd_ps_mm
        print(f"Length delta {args.delta_mm:g} mm -> resulting skew: {skew_ps:.2f} ps")
    print("Note: Include IC package flight-time (pin delay) in high-speed memory/SerDes budgets.")
    return 0


def cmd_pdn(args: argparse.Namespace) -> int:
    _require_pos(args.vdd, "--vdd")
    _require_pos(args.ripple_pct, "--ripple-pct")
    _require_pos(args.i_trans, "--i-trans")
    v_rip = args.vdd * (args.ripple_pct / 100.0)
    z_tgt = v_rip / args.i_trans
    print(
        f"PDN target impedance | Vdd={args.vdd:g} V | ripple={args.ripple_pct:g}% "
        f"({v_rip*1e3:.1f} mV) | I_trans={args.i_trans:g} A"
    )
    print(f"Z_target : {z_tgt * 1e3:.3f} mOhm ({z_tgt:.6f} ohm)")
    if args.f_max_mhz is not None:
        _require_pos(args.f_max_mhz, "--f-max-mhz")
        l_max = z_tgt / (2.0 * math.pi * args.f_max_mhz * 1e6)
        print(f"Max allowable L_PDN at f_max={args.f_max_mhz:g} MHz: {l_max * 1e9:.3f} nH ({l_max * 1e12:.1f} pH)")
    print("Note: Route high-current VRM feedback as differential Remote Sense (V_sen+/V_sen-) straight from the load pins.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_via = sub.add_parser("via", help="Via barrel area, resistance, and ampacity.")
    p_via.add_argument("--drill", type=float, required=True, help="Hole diameter (mm)")
    p_via.add_argument("--hole-type", choices=["finished", "drilled"], default="finished", help="Interpret --drill as finished or drilled diameter (default: finished)")
    p_via.add_argument("--plating-um", type=float, default=18.0, help="Copper plating thickness (um)")
    p_via.add_argument("--dt", type=float, default=40.0, help="Allowable temperature rise (C)")
    p_via.add_argument("--current", type=float, required=True, help="Target current (A)")
    p_via.add_argument("--thickness-mm", type=float, default=1.6, help="Board thickness (mm)")
    p_via.add_argument("--temp-c", type=float, default=60.0, help="Copper temperature (C)")
    p_via.add_argument("--safety", type=float, default=1.5, help="Safety factor")
    p_via.set_defaults(func=cmd_via)

    p_tr = sub.add_parser("trace", help="Trace resistance, voltage drop, and IPC ampacity table.")
    p_tr.add_argument("--width-mm", type=float, required=True, help="Trace width (mm)")
    p_tr.add_argument("--oz", type=float, default=1.0, help="Copper weight (oz)")
    p_tr.add_argument("--length-mm", type=float, required=True, help="Trace length (mm)")
    p_tr.add_argument("--current", type=float, required=True, help="Current (A)")
    p_tr.add_argument("--safety", type=float, default=1.5, help="Target safety margin")
    p_tr.add_argument("--temp-c", type=float, default=60.0, help="Copper temperature (C)")
    p_tr.add_argument("--layer", choices=["outer", "inner"], default="outer")
    p_tr.add_argument("--over-plane", action="store_true", help="Adjacent to solid GND plane")
    p_tr.set_defaults(func=cmd_trace)

    p_k = sub.add_parser("kelvin", help="Effect of shared copper resistance on shunt trip point.")
    p_k.add_argument("--shunt-mohm", type=float, required=True, help="Shunt resistance (mOhm)")
    p_k.add_argument("--shared-trace-mohm", type=float, required=True, help="Shared copper resistance (mOhm)")
    p_k.add_argument("--limit-a", type=float, required=True, help="Designed trip current (A)")
    p_k.set_defaults(func=cmd_kelvin)

    p_e = sub.add_parser("emc", help="Ott DM/CM radiated emission estimate (FCC B / CISPR 32 B).")
    p_e.add_argument("--standard", choices=["fcc-b", "cispr32-b"], default="fcc-b")
    p_e.add_argument("--freq-mhz", type=float, required=True, help="Frequency (MHz)")
    p_e.add_argument("--loop-cm2", type=float, required=True, help="DM loop area (cm^2)")
    p_e.add_argument("--current-ma", type=float, required=True, help="DM loop current (mA)")
    p_e.add_argument("--cable-m", type=float, default=0.0, help="Cable length (m)")
    p_e.add_argument("--icm-ua", type=float, default=0.0, help="Common-mode cable current (uA)")
    p_e.add_argument("--dist-m", type=float, default=3.0, help="Measurement distance (m)")
    p_e.set_defaults(func=cmd_emc)

    p_d = sub.add_parser("divider", help="Buck feedback or resistor-divider worst-case corners.")
    p_d.add_argument("--r1", type=float, required=True, help="Top resistor (ohm)")
    p_d.add_argument("--r2", type=float, required=True, help="Bottom resistor (ohm)")
    p_d.add_argument("--vin", type=float, default=5.0, help="Input voltage (divide mode)")
    p_d.add_argument("--vref", type=float, default=0.6, help="Reference voltage (buck mode)")
    p_d.add_argument("--r-tol", type=float, default=0.01, help="Resistor tolerance fraction (e.g. 0.01 = 1%%)")
    p_d.add_argument("--vref-tol", type=float, default=0.02, help="Vref/Vin tolerance fraction (e.g. 0.02 = 2%%)")
    p_d.add_argument("--mode", choices=["buck", "divide"], default="buck")
    p_d.set_defaults(func=cmd_divider)

    p_c = sub.add_parser("crystal", help="ST AN2867 crystal CL, gain margin, and drive level.")
    p_c.add_argument("--cl-pf", type=float, required=True, help="Crystal nominal load capacitance CL (pF)")
    p_c.add_argument("--cstray-pf", type=float, default=3.0, help="Stray capacitance Cs (pF)")
    p_c.add_argument("--esr-ohm", type=float, required=True, help="Crystal ESR (ohm)")
    p_c.add_argument("--gm-ma-v", type=float, required=True, help="MCU oscillator gm (mA/V)")
    p_c.add_argument("--freq-mhz", type=float, required=True, help="Frequency (MHz)")
    p_c.add_argument("--c0-pf", type=float, default=3.0, help="Shunt capacitance C0 (pF)")
    p_c.add_argument("--cprobe-pf", type=float, default=1.0, help="Probe capacitance C_probe (pF, default 1.0)")
    p_c.add_argument("--vpp", type=float, default=None, help="Measured Vpp across CL1 (V)")
    p_c.add_argument("--dl-max-uw", type=float, default=None, help="Rated max crystal drive level (uW)")
    p_c.add_argument("--type", choices=["hse", "lse"], default="hse")
    p_c.set_defaults(func=cmd_crystal)

    p_st = sub.add_parser("stub", help="Via stub quarter-wave resonance and back-drill check.")
    p_st.add_argument("--stub-mm", type=float, required=True, help="Unused via stub length (mm)")
    p_st.add_argument("--dk", type=float, default=4.2, help="Effective dielectric constant Dk_eff")
    p_st.set_defaults(func=cmd_stub)

    p_sn = sub.add_parser("snubber", help="Empirical f0/2 RC snubber sizing and resistor loss.")
    p_sn.add_argument("--f0-mhz", type=float, required=True, help="Undamped ringing frequency f0 (MHz)")
    p_sn.add_argument("--ctest-pf", type=float, required=True, help="C_test halving ringing to f0/2 (pF)")
    p_sn.add_argument("--vbus", type=float, required=True, help="Main bus voltage (V)")
    p_sn.add_argument("--fsw-khz", type=float, required=True, help="Switching frequency (kHz)")
    p_sn.set_defaults(func=cmd_snubber)

    p_rel = sub.add_parser("reliability", help="Electrolytic Arrhenius 10 C life and Psi_JT T_J estimate.")
    p_rel.add_argument("--l0-hours", type=float, default=None, help="Rated lifetime L0 (hours)")
    p_rel.add_argument("--t0-c", type=float, default=105.0, help="Rated temperature T0 (C)")
    p_rel.add_argument("--t-op-c", type=float, default=None, help="Operating temperature T_op (C)")
    p_rel.add_argument("--t-top-c", type=float, default=None, help="Package top temperature T_top (C)")
    p_rel.add_argument("--psi-jt", type=float, default=None, help="Psi_JT thermal metric (C/W)")
    p_rel.add_argument("--power-w", type=float, default=None, help="Power dissipation P_D (W)")
    p_rel.add_argument("--tj-max-c", type=float, default=150.0, help="Max junction temperature (C)")
    p_rel.add_argument("--derate", type=float, default=0.8, help="Target derating factor (default 0.8)")
    p_rel.set_defaults(func=cmd_reliability)

    p_cr = sub.add_parser("creepage", help="IPC-2221B and IEC 60664-1 creepage/clearance pre-screen.")
    p_cr.add_argument("--v-rms", type=float, required=True, help="Working voltage (V RMS, or DC with --dc)")
    p_cr.add_argument("--dc", action="store_true", help="Input is DC (V_pk = V_rms; skip sqrt(2))")
    p_cr.add_argument("--v-peak", type=float, default=None, help="Peak voltage (V; defaults to V_rms or V_rms*sqrt(2))")
    p_cr.add_argument("--u-imp-kv", type=float, default=None, help="Rated impulse withstand voltage (kV)")
    p_cr.add_argument("--pd", type=int, choices=[1, 2, 3], default=2, help="Pollution degree")
    p_cr.add_argument("--cti-group", choices=["I", "II", "IIIa", "IIIb"], default="IIIa")
    p_cr.add_argument("--insulation", choices=["functional", "basic", "reinforced"], default="basic")
    p_cr.add_argument("--altitude-m", type=float, default=2000.0, help="Operating altitude (m)")
    p_cr.add_argument("--slot-mm", type=float, default=None, help="Milled slot width (mm)")
    p_cr.set_defaults(func=cmd_creepage)

    p_th = sub.add_parser("therm", help="R_theta thermal budget and T_J calculation.")
    p_th.add_argument("--power-w", type=float, required=True, help="Power dissipation (W)")
    p_th.add_argument("--ta-c", type=float, default=25.0, help="Ambient temperature (C)")
    p_th.add_argument("--rth-jc", type=float, required=True, help="R_theta,JC (C/W)")
    p_th.add_argument("--rth-cs", type=float, default=0.0, help="R_theta,CS (C/W)")
    p_th.add_argument("--rth-sa", type=float, required=True, help="R_theta,SA or ambient (C/W)")
    p_th.add_argument("--tj-max-c", type=float, default=150.0, help="Max junction temperature (C)")
    p_th.add_argument("--derate", type=float, default=0.8, help="Target derating factor (default 0.8)")
    p_th.set_defaults(func=cmd_therm)

    p_bk = sub.add_parser("buck", help="Buck L, ripple, I_sat, C_in RMS, and C_out sizing.")
    p_bk.add_argument("--vin", type=float, required=True, help="Input voltage (V)")
    p_bk.add_argument("--vout", type=float, required=True, help="Output voltage (V)")
    p_bk.add_argument("--iout", type=float, required=True, help="Output current (A)")
    p_bk.add_argument("--fsw-khz", type=float, required=True, help="Switching frequency (kHz)")
    p_bk.add_argument("--ripple-ratio", type=float, default=0.3, help="dI_L / I_out ratio (default 0.3)")
    p_bk.add_argument("--vripple-mv", type=float, default=30.0, help="Target output ripple (mVpp)")
    p_bk.set_defaults(func=cmd_buck)

    p_fl = sub.add_parser("filter", help="RC/LC filter cutoff, Q, and Middlebrook SMPS stability.")
    p_fl.add_argument("--mode", choices=["rc", "lc"], default="lc")
    p_fl.add_argument("--r-ohm", type=float, required=True, help="R for RC mode, series R/ESR for LC mode (ohm)")
    p_fl.add_argument("--c-uf", type=float, required=True, help="Capacitance (uF)")
    p_fl.add_argument("--l-uh", type=float, default=None, help="Inductance for LC mode (uH)")
    p_fl.add_argument("--vin", type=float, default=None, help="SMPS Vin for Middlebrook check (V)")
    p_fl.add_argument("--pin-w", type=float, default=None, help="SMPS Pin for Middlebrook check (W)")
    p_fl.set_defaults(func=cmd_filter)

    p_sk = sub.add_parser("skew", help="Differential skew <-> trace length delta conversion.")
    p_sk.add_argument("--dk-eff", type=float, default=3.8, help="Effective dielectric constant Dk_eff")
    p_sk.add_argument("--skew-ps", type=float, default=None, help="Allowable max skew (ps)")
    p_sk.add_argument("--delta-mm", type=float, default=None, help="Physical length delta (mm)")
    p_sk.set_defaults(func=cmd_skew)

    p_pd = sub.add_parser("pdn", help="PDN target impedance (Z_target) and max inductance.")
    p_pd.add_argument("--vdd", type=float, required=True, help="Supply rail voltage (V)")
    p_pd.add_argument("--ripple-pct", type=float, required=True, help="Allowable ripple (%%)")
    p_pd.add_argument("--i-trans", type=float, required=True, help="Transient load step (A)")
    p_pd.add_argument("--f-max-mhz", type=float, default=None, help="Target upper frequency (MHz)")
    p_pd.set_defaults(func=cmd_pdn)

    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
