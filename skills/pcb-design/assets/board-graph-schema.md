# Board Graph (`design/board-graph.json`)

One file holds what the schematic cannot tell: datasheet limits, rail voltages, load currents, and which parts form a block. Connections, R/C/L values, and footprints are always read from the exported KiCad XML netlist, copper from `.kicad_pcb`. Nothing is typed twice.

```bash
python3 -B <S>/scripts/board_graph.py draft netlist.xml --out design/board-graph.json     # finds regulators, fuses, clamps, loads
python3 -B <S>/scripts/board_graph.py check design/board-graph.json netlist.xml            # schematic stage
python3 -B <S>/scripts/board_graph.py check design/board-graph.json netlist.xml --board board.kicad_pcb --out design/gates/graph.json
```

**Exit codes:** `0` everything asked was calculated and is inside its limit | `1` at least one violation | `2` something is missing. `2` means *not finished*, never *fine*. `--strict` (release gate) also returns `2` for open REVIEW lines and assumptions nobody accepted.

**How to work with it:** fill the draft from datasheets, run it, and answer the `MISSING` lines first: each one names the field it needs. The JSON report lists them under `todo`, and the solved voltages, currents, losses, and temperatures under `operating_point`. Start with one block (`--block NAME`), finish with the whole board.

## Example

```json
{
  "schema_version": 1,
  "ambient_c": [-20, 50],
  "copper_oz": [2, 1],
  "supplies": {"VBAT": {"connector": "J1", "v_range": [18, 30], "i_max_a": 10}},
  "nets": {"VBAT": {"v_range": [18, 30]}, "+5V": {"v_range": [4.9, 5.1]}},
  "nodes": {
    "U1": {"source": "maker datasheet rev. C, table 6.5",
           "limits": {"vin_min": 6, "vin_max": 65, "iout_max": 3, "ilim_min": 3.8, "fsw_khz": [380, 420], "rds_hs_mohm": 90, "rds_ls_mohm": 55,
                      "tj_max": 150, "rth_ja": 38, "vref": [0.985, 1.015], "t_ss_ms": 5}},
    "L1": {"source": "maker datasheet", "limits": {"isat_a": 6.1, "irms_a": 4.5, "dcr_mohm": 28}},
    "U2": {"source": "MCU datasheet, table 14", "limits": {"v_abs_max": 6},
           "pin_specs": {"PA0": {"role": "cmos_in", "logic": "CMOS_3V3", "domain": "+3V3"}}}
  },
  "blocks": [
    {"name": "5 V buck", "type": "buck", "ic": "U1", "in": "VBAT", "out": "+5V", "ripple_max_mv": 50,
     "critical_loops": [{"name": "hot loop", "pins": ["C1.1", "U1.2", "U1.5", "C1.2"], "di_dt_a_ns": 1.0}],
     "evidence": {"stability": {"file": "design/sim/loop.md", "reviewed_by": "A. Reviewer"}}},
    {"name": "logic", "type": "load", "in": "+5V", "parts": ["U2"], "current_a": 0.4, "peak_a": 0.9, "source": "datasheet sum, sheet 3"}
  ],
  "evidence": {"startup": "design/sim/startup.md", "fault": "NA: bench fixture, used under supervision", "protection": "design/sim/short.md"}
}
```

## Blocks

| `type` | Names these parts | Limits each part needs |
|---|---|---|
| `buck`, `boost` | `ic`, `in`, `out` (inductor is found on the switch pin) | IC: `vin_min vin_max iout_max ilim_min fsw_khz rds_ls_mohm tj_max rth_ja` + `rds_hs_mohm` (buck) or `vsw_max` (boost); inductor: `isat_a irms_a dcr_mohm` |
| `buck_boost` (four switches, one coil) | `ic`, `in`, `out` (coil and transistors are found by the wiring) | controller: `vin_min vin_max ilim_min fsw_khz tj_max rth_ja`; each transistor: as for `half_bridge`; switches inside the chip: also `iout_max rds_hs_mohm rds_ls_mohm vsw_max`; inductor: `isat_a irms_a dcr_mohm` |
| `linear` | `ic`, `in`, `out` | `vin_max vdo_v iout_max tj_max rth_ja` |
| `series` (fuse, diode, eFuse, shunt, ferrite bead, FET against reverse polarity) | `part`, `in`, `out` | `i_max_a`, `vgs_max` of a FET, plus `p_max_w` or `tj_max` + `rth_ja`, and `r_mohm` / `vf_v` |
| `switch` | `part`, `in`, optional `out` or `low_side: true` | `vds_max rds_hot_mohm tj_max rth_ja` |
| `half_bridge`, `three_phase_bridge` | `high`/`low` or `high_fets`/`low_fets`, `in`, `current_a` (phase), `bus_current_a`, `fsw_khz` | switch limits + `t_on_ns t_off_ns qg_nc` |
| `filter` | `l`, `in`, `out` | `dcr_mohm isat_a irms_a` |
| `clamp` | `part`, `in`, `protects` | `vrwm vc_max`, and `v_abs_max` of every protected part |
| `led` | `in` (a rail, or the net of a controller pin that drives it), `r` (its resistor), `parts` (LEDs and resistor), optional `duty` | each LED `vf_v i_max_a` |
| `load`, `mcu`, `interface`, `sensor`, `analog` | `in`, `parts`, `current_a`, `peak_a`, `source` | none |
| `other` | `parts`, `reason` | nothing is calculated, so say why |

`rth_jc` + `rth_cs` + `rth_sa` may replace `rth_ja`. Every `limits` entry needs a `source`; a node's `kind` is optional. A FET that must be able to disconnect its output is a `switch`, not a `series` part: only there is a body diode that bypasses it an error. A current may be stated on any block; otherwise it is added up from the loads below it.

**A buck with a diode** instead of a lower transistor: leave `rds_ls_mohm` out. The diode between the switch node and ground is found by itself and needs `vf_v`, `i_max_a`, `v_abs_max`, and `p_max_w` or `rth_ja` + `tj_max`. It is judged for current, reverse voltage, heat, and direction.

**A four-switch buck-boost** takes `in` and `out` as the nets at the drains of its upper transistors; current shunts before and after it are `series` blocks of their own. `ilim_min` is the lowest peak current of the coil at which the controller limits: sense voltage over sense resistor. `gate_supply_v` is the voltage that feeds the gate drive, if that is not the input. Above V_out the input leg is calculated as a buck, below it the output leg as a boost. Within 10 % of V_out most controllers run both legs with a higher coil current, each in its own way, so a limit that only breaks there is a `REVIEW`. Converters with two switches and two diodes are refused, because their coil carries more.

**An inductive load** (pump, motor, relay, valve) needs a way for its current when its switch opens. Write `"inductive": true` into its `load` block, or into the `switch` block of a switch to ground. A load that no `switch` block turns off is listed as not judged. Without a diode or clamp that is a violation then; without the word, a telling name is a question. `false` ends it, for example for a fan with its own driver. `"active_clamp": true` in the `switch` block says that the switch clamps by itself.

**A measuring shunt** gets `i_rms_a` and `p_max_w` from its datasheet, with two connections or four. The size alone does not tell: a metal shunt in 2512 often carries 2 to 3 W, a chip resistor 1 W.

**Parallel parts** go into one `series` or `switch` block: `"part": "Q2", "parallel": ["Q3", "Q4"]`. The hardest-working one is judged with `unbalance` (default 1.2) times its even share. Parts that sit between the same two nets but are not listed are reported.

**Ground with another name:** a net tie is followed by itself. List a return behind a low-side shunt under `grounds` (`["PACK-"]`), otherwise its voltages are unknown.

**Nets that ride on another net** (high-side gates, cell taps, sense lines, charge pumps) get `rides`: `"VC2": {"rides": {"on": "VC1", "v": [2.5, 4.25]}}` or `"GATE": {"rides": {"on": "VOUT", "v": [-0.5, 12]}}`. Their range follows from that net, and the voltage between two of them is the difference at one moment, not highest minus lowest. Without it a 4 V capacitor between two cell taps looks like a 67 V one.

**Two switches back to back** (battery protection, load switch with reverse blocking) are two `switch` blocks in series. Their opposed body diodes are recognised; a load on the net between them makes the bypass an error again.

**Parts that are not fitted** (`dnp` on symbol or sheet) take no part in the calculation. KiCad assembly variants are not read: export one netlist per variant and check each.

**Spacing** for 30 V and more follows IPC-2221B. The rows for soldered pads and masked tracks come from a third-party table of IPC-2221C, not from the standard itself; compare with the standard before certification. Two nets that are as close as the pins of their own chip are a `REVIEW`, because no layout can change that.

**Capacitor ratings** are read from `limits.v_abs_max`, the value (`10uF 50V`), or a symbol field such as `Voltage` or `Remarks: min. 100V`.

Optional fields that replace an assumption or add a check: `efficiency` (0 to 1), `t_sw_ns`, `c_sw_pf`, `iq_ma`, `rds_is_hot`, `rds_ref_c`, `rds_alpha`, `tol`, `t_ss_ms`, `ton_min_ns`, `toff_min_ns`, `f_foldback` (the datasheet says the chip lowers its frequency below `ton_min_ns` and keeps regulating), `ven_rise_v`, `diode_vf_v`, `v_ovp_max`, `t_edge_ns` (current change-over for the hot-loop spike, default 5), `io_v` (the part makes its own I/O supply), `i_peak_max_a` (pulse rating), `ilim_max`, `cmos_pass` (drop-out falls with current), `c_out_min_uf` (least output capacitance the regulator needs), `i_max_from_r` (`{"ref": "R5", "amp_ohm": 820}`: a resistor sets the current limit), `ta_max` (highest air temperature), `vcp_boost_v` (charge pump above the supply, default 10), `vgs_max`, `vgs_th`, `vz_v` (Zener diode), `v_plateau_v` and `qsw_nc` (gate plateau and switching charge), `vsd_v`, `qrr_nc`, `coss_pf`, `t_dead_ns`; capacitors `c_eff_uf`, `esr_mohm`, `i_rms_max_a`, `life_hours`, `t_rated_c`, `self_heat_c`, `min_life_hours`; resistors `p_max_w`, `i_rms_a`; fuses `i2t_a2s`, protected parts `i2t_max_a2s`; crystals `freq_mhz`, `cl_pf`, `esr_ohm`, `c0_pf`, `gm_ma_v`, `c_stray_pf`, `internal_load_pf`, `vpp`, `dl_max_uw`. Blocks: `overshoot_v`, `vgs_drive_v`, `gate_supply_max_ma`, `startup_load_a`, `r_tol`, `inductive`, `active_clamp`, `gate_supply_v`, `damping_ohm` + `damping_c_uf`, `stall_worst_case`, `thermal_group_rth_c_per_w`, `ports`. Board: `enclosure_c_per_w`, `trace_rise_c`, `r_tol`, `fmea_targets`, `single_fault_required`, `not_applicable`, `accepted_assumptions`. **A field the engine does not know is reported, not ignored.**

## Pins (`pin_specs`, by pin number or name)

`role`: `cmos_in cmos_out cmos_io open_drain analog_in analog_out power_in power_out gate_drv en fb passive`. `logic`: `CMOS_1V8 CMOS_3V3 CMOS_5V TTL_5V I2C_3V3 I2C_5V`, one from `logic_families`, or an object with `vdd vil_max vih_min vol_max voh_min`. `domain` is the supply net of the pin's ESD diodes (`domain_plus_v` above it they conduct, default 0.3); `v_abs_max`, `v_abs_min`, `five_v_tolerant`, `clamp_max_ma` (default 2) set its limits. `internal_pull_up`, `external_pull_up`, `r_source_ohm`, `r_in_ohm`, `c_in_pf`, `max_rise_ns` describe what the schematic does not show. Three more say what a pin's voltage must achieve: `trip_v` (threshold range) with `trips` (`{"net": "VBAT", "range": [11, 13]}`) checks a UVLO, OVP, or comparator divider; `strap: "high"` or `"low"` checks a boot pin. Without `clamp_max_ma`, current through a protection diode in normal operation is a violation. Nets with `powered_when` are also tested while that supply is off; `c_bus_pf`, `clearance_min_mm`, and known copper `parasitics` (`r_mohm_total`) may be given per net. A port has `net`, `dir` (`in`/`out`), `v_range`, `i_max_a`, `ripple_max_mv`, and `ored: true` where several sources may feed one net. A critical loop takes `di_dt_a_ns`, `max_l_nh`, or both; without one, the hot loop of a buck or boost is found from the nearest capacitor.

## The designer's own numbers (`formulas`)

Thresholds, current loops, timing, a limit set by a resistor: what you calculate once by hand goes stale when somebody changes a part. Store it, and every run repeats it with the values of the netlist and all tolerances at their ends:

```json
"formulas": [
  {"name": "load switch limit", "expr": "25230 / (R9 / 1000) ** 1.016", "min": 300, "unit": "mA", "source": "TPS2553 datasheet, eq. 3"},
  {"name": "input 1 threshold", "expr": "8.2 + 1.35 / R32 * R30", "max": 15, "unit": "V", "source": "ISO1212 datasheet, 8.2"},
  {"name": "20 mA at the converter", "expr": "0.021 * R38", "max": 3.0, "unit": "V", "source": "ADC range at 3.3 V supply"},
  {"name": "ripple at the feedback pin", "expr": "(v(\"VIN\") - v(\"+5V\")) * 2.5e-6 / (R5 * C7)", "min": 0.02, "unit": "V", "source": "LM5164 datasheet, type 3 injection"}
]
```

Allowed: `+ - * / **`, `sqrt log exp abs min max`, `par(R1, R2)` for parallel, part names (ohm, farad, henry, Zener volts), `v("NET")` (its `v_range`), `lim("U1", "vref")`, and `part("R1@RN1")` for one resistor of a pack. Tolerance: `limits.tol`, a percentage in the value, or 1 % (R, `r_tol`), 10 % (C), 20 % (L), 5 % (Zener). The ends are combined, which is exact as long as the result only rises or only falls with each value. A part that a formula needs and that is gone is a violation, so name every part without which the circuit does not work.

**Chip supplies:** `vin_min` and `vin_max` on any chip with one supply are compared with the range of its rail. **I2C:** `nodes.<ref>.i2c_addr` is `"0x48"`, `{"base": "0x48", "pins": {"A0": 1, "A1": 2}}`, or `{"pin": "ADDR", "map": {"GND": "0x48", "+3V3": "0x49"}}`; two chips with one address on a bus are a violation. **Reset:** `nets.<name>.reset` is `"low"` or `"high"`, the level a control line needs before the firmware runs, or `{"level": "low", "boot": "pull-up", "by": "..."}`: `boot` is what the boot ROM does with the pin (`low`, `high`, `pull-up`, `pull-down`), `by` names who holds the line when no resistor does. Both moments are judged: first with every pin of the controller open, then with what the ROM does (an internal pull counts as 25 kohm). Limits are 30 % and 70 % of the controller supply, or the `logic` of the receiving pin. **Protection diodes** on signals and buses: give `vrwm` and the `v_range` of the line, for a bus with its common-mode range.

## What is checked

| | Question | Method |
|---|---|---|
| C1 | Does the file agree with the netlist, and is every power part calculated by some block? | names, wiring, sources, coverage |
| C2 | Do pins fit together, also with one supply off? | logic margins, divider-aware back-feed current, pull-ups, rise time, port contracts, netlist rules |
| C3 | What voltage and current does every rail have at the lowest and highest input? | nodal analysis + converter power balance, drop-out included |
| C4 | Is every part inside its rating there? | V, I, ripple current, `I_sat`, dissipation, derating, clamp coordination |
| C5 | Ripple, filter damping, start-up current, crystal margin | formulas, each compared with `ngspice` where KiCad or a system library provides it |
| C6 | Where do temperatures settle? | loss and `R_DS(on)(T_J)` iterated together; runaway is reported |
| C7 | Does the real copper carry it, and what does one failed divider resistor do? | current-flow solution of tracks, vias, and pours; IPC-2221 capacity and voltage spacing; loop inductance estimate; fault injection |
| C8 | Do the hand calculations, chip supplies, bus addresses, and reset levels still hold with these values? | stored formulas over all tolerances; `ILIM` resistors and gate limits nobody entered are `MISSING` |
| open | What did nobody calculate? | asks for an evidence file, or `"NA: reason"`; `{"file", "reviewed_by"}` closes it |

Spacing of nets that reach 30 V is measured between tracks, vias, and real pad shapes. Below 150 V, soldered pads closer than the IPC-2221 component-lead row fail; distances that are only safe under solder mask or coating are collected in one REVIEW line. Distances to **pours** are not measured: put those nets in a net class and let DRC check them.

## What it cannot prove

Control-loop stability, EMI, magnetic coupling between parts, real airflow and copper-dependent `R_thJA`, switching-loop ringing beyond a length-based inductance estimate, surge and ESD currents, mechanical stress, and anything about a datasheet value that was typed wrongly. Ground-return copper is not solved. Those need simulation, measurement, or a second reader.
