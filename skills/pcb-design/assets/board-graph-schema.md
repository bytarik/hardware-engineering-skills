# Unified Board Graph Schema (`design/board-graph.json`)

> **Architecture contract (v0.1, EXPERIMENTAL).** One canonical bipartite graph (`Component/Pin Nodes` <-> `Net Nodes`, grouped into `Blocks / Subgraphs`) that unifies schematic topology, datasheet limits, electrical/thermal physics, independent SPICE cross-checking, PCB parasitic back-annotation, and worst-case / single-fault FMEA.

## 0. Core Invariants (Non-Negotiable)

1. **Single Source of Truth:** Schematic connectivity, R/C/L values, footprints, and KiCad pin types are always read from the exported KiCad XML netlist (`netlist.xml`) and never trusted if duplicated manually. PCB geometry and copper parasitics are always read from `.kicad_pcb`.
2. **Fail-Closed by Construction:** Missing datasheet limits, missing `source` citations, empty inputs, ungrouped active/power parts, ambiguous nets, or unavailable external solvers (`ngspice`) **never** return exit code `0` (`PASS`). Exit codes:
   - `0`: Every requested check passed with zero violations and zero missing inputs.
   - `1`: At least one electrical, physical, or contract `VIOLATION`.
   - `2`: `UNCHECKABLE` — missing data, incomplete coverage, unverified assumption under `--strict`, or solver unavailable.
3. **Block-First, Then Whole-Board, Then Post-Layout Back-Annotation:**
   - Every block can be audited standalone (`--block NAME`) against its `ports` contract before layout.
   - Once blocks pass schematic verification (`stage: "schematic"`), PCB placement/routing locks (`stage: "layout_locked"`), and `.kicad_pcb` parasitics (`R`, `L`, via current sharing, return-path gaps) are written back onto graph edges so the **exact same electrical/thermal checks re-run with real copper physics**.
4. **Seven Independent Checks (Multi-Axis Verification):**
   - **C1 `integrity`:** Netlist agreement, part coverage, datasheet provenance, contradiction detection, zero/reversed limit rejection (`rth_ja` or `rth_jc + rth_sa`).
   - **C2 `interface`:** Pin direction conflicts, CMOS/TTL logic margins (`V_OH/V_IH`, `V_OL/V_IL`), cross-domain **back-feed / ESD clamp injection current** (including powered-off rail scenarios), **signal integrity RC / open-drain rise time** (`c_in_pf`, `c_bus_pf`, `max_rise_ns`), block port contract matching, polarity & protection topology, I2C/USB-C/gate-drive/channel consistency.
   - **C3 `kcl_solver`:** General **Modified Nodal Analysis (MNA)** for arbitrary linear resistor networks (with optional `r_tol` worst-case tolerance corners) coupled with power-stage fixed-point solver (`buck`, `boost`, `linear`, `series`, `switch`, `half_bridge`, `three_phase_bridge` with conduction + switching + dead-time `t_dead_ns` + reverse recovery `qrr_nc` + `coss_pf`, `filter`), enforced by board-wide **energy conservation** (`P_in == P_load + P_loss`).
   - **C4 `stress`:** Pin-level and component-level absolute max checks (`V`, `I_cont`, `I_peak`, `I_rms`, `P`, `vgs_max` vs `vgs_drive_v`, gate-drive supply `gate_supply_max_ma`), temperature/voltage derating (MLCC DC-bias, tantalum 50%, resistor thermal derating > 70 C, inductor `I_sat`), **buck input/output capacitor RMS ripple current (`i_rms_max_a`) & electrolytic Arrhenius 10 C life (`life_hours`, `t_rated_c`)**, TVS standoff/clamping vs protected `V_abs_max`, fuse `I^2t` coordination.
   - **C5 `dynamics_spice`:** Buck capacitive + **ESR (`esr_mohm`)** output ripple, LC filter damping (Middlebrook `|Z_out| vs |Z_in|`), start-up/inrush & hot-plug energy, **ST AN2867 crystal oscillator physics** (`Y*` load capacitors `C_L`, gain margin `>= 5x`, drive level), and **automatic SPICE netlist generation + `libngspice` cross-verification** (MNA DC, whole-board DC power, LC filter `.ac`, and switched-mode buck `.tran` waveforms).
   - **C6 `electro_thermal`:** Coupled electro-thermal fixed-point loop (`P_loss(T_J)` -> `T_J = T_A + dT_enclosure + R_th * P_loss` -> temperature-dependent `R_DS(on)(T_J)` -> iterate); supports full heatsink chains (`rth_jc + rth_cs + rth_sa`), dual-die packages, **shared-heatsink/copper thermal groups (`thermal_group_rth_c_per_w`)**, and explicitly detects **thermal runaway**.
   - **C7 `pcb_and_fmea`:** Post-layout back-annotation from `.kicad_pcb` (adaptive `copper_solver.py` 2D KCL pour resistance & via sharing, multi-segment + via resistance fed back into C3 rail-drift re-solve, switching-loop `L * di/dt` voltage spike, **spatial-hashed IPC-2221B / IEC 60664 HV clearance** using true rotated-rectangle pad distances and C3 simultaneous `|dV|`) + **single-fault FMEA** (open/short of buck feedback dividers and MNA voltage dividers -> MCU ESD clamp current).

## 1. Top-Level JSON Structure

```json
{
  "schema_version": 1,
  "board": "my-board",
  "ambient_c": [-20, 50],
  "copper_oz": [2.0, 1.0],
  "enclosure_c_per_w": 0.0,
  "trace_rise_c": 10.0,
  "supplies": {
    "VBARA": {"connector": "J101", "v_range": [18.0, 56.0], "i_max_a": 40.0, "source": "Battery pack spec"}
  },
  "logic_families": {
    "CMOS_3V3": {"vdd": 3.3, "vil_max": 0.99, "vih_min": 2.31, "vol_max": 0.4, "voh_min": 2.9}
  },
  "nets": {
    "+3V3": {"class": "power_rail", "v_range": [3.23, 3.37], "powered_when": "always", "ref_plane": "GND"}
  },
  "nodes": {
    "U201": {
      "kind": "regulator_buck",
      "source": "TI SNVSAU4D Rev Feb 2026, Table 5.3-5.5",
      "limits": {"vin_min": 6, "vin_max": 100, "iout_max": 1.0, "ilim_min": 1.25, "fsw_khz": [343, 463], "rds_hs_mohm": 725, "rds_ls_mohm": 330, "tj_max": 150, "rth_ja": 43.4, "vref": [1.181, 1.218]},
      "pin_specs": {
        "VIN": {"role": "power_in", "v_abs_min": -0.3, "v_abs_max": 100.0},
        "EN":  {"role": "en", "v_abs_min": -0.3, "v_abs_max": 100.0, "v_rise": 1.55}
      }
    }
  },
  "blocks": [
    {
      "name": "15 V buck",
      "type": "buck",
      "stage": "schematic",
      "ic": "U201",
      "in": "BESLEME_G",
      "out": "+15V",
      "parts": ["C20[6-9]"],
      "ports": [
        {"net": "BESLEME_G", "dir": "in",  "v_range": [17.9, 56.0]},
        {"net": "+15V",      "dir": "out", "v_range": [14.4, 15.6], "i_max_a": 1.0, "ripple_max_mv": 100}
      ],
      "critical_loops": [
        {"name": "U201_hot_loop", "pins": ["C202.1", "U201.VIN", "U201.SW", "C202.2"], "max_l_nh": 15.0, "di_dt_a_ns": 0.1}
      ]
    }
  ],
  "fmea_targets": ["R201", "R202", "D201"],
  "accepted_assumptions": [],
  "evidence": {}
}
```

## 2. Built-In Standard Logic Families

When a pin references a standard family name, built-in JEDEC/datasheet thresholds apply unless overridden under top-level `logic_families`:
- `CMOS_1V8`: `vdd=1.8`, `vil_max=0.63`, `vih_min=1.17`, `vol_max=0.45`, `voh_min=1.35`
- `CMOS_3V3`: `vdd=3.3`, `vil_max=0.99`, `vih_min=2.31`, `vol_max=0.40`, `voh_min=2.90`
- `CMOS_5V`:  `vdd=5.0`, `vil_max=1.50`, `vih_min=3.50`, `vol_max=0.50`, `voh_min=4.40`
- `TTL_5V`:   `vdd=5.0`, `vil_max=0.80`, `vih_min=2.00`, `vol_max=0.40`, `voh_min=2.40`
- `I2C_3V3`:  `vdd=3.3`, `vil_max=0.99`, `vih_min=2.31`, `vol_max=0.40`, `voh_min=2.90` (open-drain)
- `I2C_5V`:   `vdd=5.0`, `vil_max=1.50`, `vih_min=3.50`, `vol_max=0.40`, `voh_min=4.40` (open-drain)

## 3. Pin-Level Back-Feed & Absolute-Max Rules (C2)

For every pin with `domain` (e.g. `"+3V3"`) and no `five_v_tolerant` / explicit `v_abs_max` above the driving net:
- Default ESD diode clamp voltage is `V(domain) + domain_plus_v` (default `0.3 V`).
- Under **both** normal operation and **partial-power states** (`powered_when` of driving net is active while `powered_when` of pin's `domain` is OFF -> `V(domain) = 0 V`), if the net voltage `V_net > V_clamp`:
  - Total series limiting resistance `R_total = R_onboard_series + r_source_ohm` (where `r_source_ohm` optionally models off-board series protection behind a connector pin) is computed from the netlist graph.
  - Estimated clamp injection current `I_clamp = (V_net - V_clamp) / max(R_total, 1.0)`.
  - If `I_clamp > clamp_max_ma` (default `2.0 mA`), a `VIOLATION [back-feed]` or `VIOLATION [pin-overvoltage]` is emitted.
- For low-side load switches (`type: "switch"`, `low_side: true`) whose drain drives an off-board load returned to the supply rail, C1 verifies a ground or `< 1 ohm` shunt return instead of requiring the supply rail directly on the MOSFET pins.

## 4. What This Graph Cannot Prove Alone

Even with all 7 checks passing (`rc 0`), software graph analysis **cannot** prove:
- 3D electromagnetic / magnetic near-field coupling (e.g., power inductor flux coupling into an adjacent current shunt),
- Radiated EMI / cable common-mode emissions (CISPR 32 / FCC),
- Real enclosure airflow, solder voiding, and board-level thermal gradients beyond lumped thermal networks,
- Physical ESD / EFT / surge chassis currents and mechanical stress.

Those remain explicit evidence/measurement gates and are never silently marked as proven.
