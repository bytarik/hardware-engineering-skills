# Block Workbook Schema (`design/blocks.json`)

> **Experimental.** It has been tried on one real supply circuit. Use it to find errors, not to prove there are none.

One file that carries a design from part limits to copper. `scripts/block_check.py` reads it together with the KiCad XML netlist and works in the order an engineer would: **part limits → blocks → current tree → calculations per block → the whole board solved as one circuit → copper paths**. A step with missing input is `UNCHECKABLE`, and so is every block that feeds it.

```bash
kicad-cli sch export netlist --format kicadxml -o design/gates/netlist.xml board.kicad_sch
python3 -B <S>/scripts/block_check.py draft design/gates/netlist.xml --out design/blocks.json      # finds regulators, inductors, fuses, load groups
# fill every null from the datasheet, then:
python3 -B <S>/scripts/block_check.py check design/blocks.json design/gates/netlist.xml --out design/gates/blocks.json
# after routing, add the board; supply paths are taken from the netlist (pours, ground return, and unnamed inputs are not judged here):
python3 -B <S>/scripts/block_check.py check design/blocks.json design/gates/netlist.xml --board board.kicad_pcb --write-copper design/copper.json
```

## 1. Top level

| Field | Meaning |
|---|---|
| `ambient_c` | `[min, max]` air temperature at the board, inside the enclosure |
| `copper_oz` | `[outer, inner]` finished copper; needed with `--board` |
| `supplies` | `{"VBAT": "J1"}`: nets that come from outside and the connector they enter at (`null` if unknown; its copper is then not judged). Every other input net must be the `out` of a block |
| `nets` | Net name → `[min, max]` volts in normal operation, including drops of upstream diodes and fuses |
| `parts` | Reference → limits **from the datasheet** plus `source` (document, revision, table). No source, no calculation |
| `blocks` | See below |
| `evidence` | Board-level answers: `fault`, `startup`, `protection` → evidence file, or `"NA: reason"`. Block topics such as `stability` go into the block's own `evidence` |
| `enclosure_c_per_w`, `trace_rise_c` | Optional: air rise inside the enclosure per watt; allowed copper rise (default 10 °C) |

Resistor, capacitor, and inductor values, the feedback divider, and the switch node are read from the netlist. Do not copy them here.

## 2. Block types

Every block has a unique `name` and a `type`. `parts` accepts patterns (`"C20[6-9]"`, `"U7*"`) and also states which parts the block accounts for.

| `type` | Block fields | Required part limits | Computed |
|---|---|---|---|
| `buck` | `ic`, `in`, `out`, optional `ripple_max_mv`, `startup_load_a` | IC: `vin_min`, `vin_max`, `iout_max`, `ilim_min`, `fsw_khz`, `rds_hs_mohm`, `rds_ls_mohm`, `tj_max`, `rth_ja`; optional `vref`, `ilim_max`, `ton_min_ns`, `toff_min_ns`, `iq_ma`, `t_ss_ms`, `t_sw_ns`, `c_sw_pf`, `efficiency` (`vref` is required when the feedback pin is on a divider, `ven_rise_v` when the enable pin is). Inductor: `isat_a`, `irms_a`, `dcr_mohm`, optional `tol` | V_out corners, ripple, peak vs. current limit and saturation, on/off-time limits, `T_J`, input-capacitor RMS, start-up current into the output capacitors |
| `linear` | `ic`, `in`, `out` | `vin_max`, `vdo_v`, `iout_max`, `tj_max`, `rth_ja`; `cmos_pass: true` lets dropout scale with current | headroom, current, `T_J` |
| `series` | `part`, `in`, `out` (fuse, diode, load switch, shunt, bead) | `i_max_a`, `vf_v` or `r_mohm`, and `p_max_w` or `rth_ja` + `tj_max` | current, drop vs. stated output range, loss |
| `switch` | `part`, `in`, `current_a`, `source`, optional `overshoot_v` | `vds_max`, `rds_hot_mohm`, `tj_max`, `rth_ja` | V_DS, `T_J` |
| `half_bridge` | `high`, `low`, `in`, `current_a` (phase RMS), `bus_current_a`, `fsw_khz`, `source`, optional `overshoot_v` | `vds_max`, `rds_hot_mohm`, `t_on_ns`, `t_off_ns`, `qg_nc`, `tj_max`, `rth_ja` | V_DS, `T_J` (lower bound), gate-supply current |
| `filter` | `l`, `in`, `out`, optional `damping_ohm` + `damping_c_uf` | `dcr_mohm`, `isat_a`, `irms_a` | inductor current, swept peak output impedance vs. converter input impedance |
| `clamp` | `part`, `in`, `protects` | `vrwm`, `vc_max` (at the surge current you design for); `v_abs_max` of each protected part | standoff and clamping order |
| `load` | `in`, `parts`, `current_a`, optional `peak_a`, `source` | – | adds to the current tree |
| `other` | `parts` | – | nothing; states that these parts carry no relevant power. They are counted in the output as not calculated |

## 3. Checks on the board as a whole

- **Agreement:** the workbook is only a claim. Stated input and output nets must be on the matching pins, stated ratings must not exceed the rating written in the schematic value, and a grounded enable pin or a capacitor above its voltage is reported.
- **Coverage:** every `U`, `Q`, `L`, `F`, `K`, `T` and every diode or bead on a rail belongs to a block, and an IC with supply pins on two rails is counted on both.
- **Resistors:** power and voltage of every chip resistor on a known rail, against its size. An unknown far end is assumed to lie between ground and the rail. That is wrong next to negative, boosted, or bootstrap nets: list those under `nets`.
- **Working point:** voltages are carried down from the input and currents up from the loads until both agree, at the lowest and the highest input. The result must balance (`power in = loads + losses`) and every solved voltage must lie in its stated range.
- **Copper (`--board`):** each net is solved as a maximum-flow problem in which every track and via can carry its IPC-2221 current. This covers shared trunks, vias in series, and layer weights. It is an upper bound: parallel tracks and vias are assumed to share perfectly, while real current follows resistance (three parallel vias once shared `60/26/15%`). Nets with pours, usually the main current paths, are written to `copper.json` and are **not** judged here; neither is the ground return.

## 4. Reading the result

- `VIOLATION` (rc 1): over a limit.
- `REVIEW` (rc 0, or rc 2 with `--strict`): above 80% of a limit, within 25 °C of `T_J,max`, or a judgement the script cannot make. Use `--strict` for a release gate: `REVIEW` and `STATED` lines and every assumption that is not copied into `accepted_assumptions` then return rc 2, so a person has to decide.
- `MISSING` / `UNCHECKABLE` (rc 2): a part in no block, a rail nobody feeds, a load nobody counted, or an unanswered question. Never a pass.
- `STATED` (rc 0): answered by a file, not computed. The script does not judge the file; the reviewer does.
- `ASSUMED` (rc 0): every default the script used. Replace those that matter with datasheet values.

**How far to trust it:** with ideal parts in continuous conduction, the ripple, peak, RMS, and input-capacitor formulas agreed with a switching simulation in `ngspice` within 1.5%, capacitive output ripple within 6%, and filter impedance within 1%; the whole-board working point agreed within 0.1%. ESR, ESL, saturation, and light-load modes were not part of that comparison. The regulator loss estimate was tuned on one published efficiency curve (`100 V` part) and tested on one other (`17 V` part, about 20% low at `15 V`, `1 A`); other parts are untested, so prefer `efficiency` from the datasheet. Load currents are only as good as their `source`.

**Blind score:** an outside reviewer picked faults for one real supply circuit without knowing the rules. First runs caught 4 of 10, and after generalizing the misses 7 of 10 different ones. Expect it to miss faults on your board too.

**Not covered:** converter types other than buck and linear, connector and shunt ratings (add them as `series` blocks), capacitor ripple-current ratings, and capacitor voltage when the rating is not written in the schematic value or a net has no range (`netlist_rules.py --rails --bom` also reads ratings from the BOM), loop phase margin, transient response, conducted and radiated noise, reverse recovery, heat shared between neighbouring parts, FET linear-mode SOA, and surge energy. Use `ngspice`, vendor tools, and bench measurement, and attach the result as evidence. `R_θJA` from a datasheet belongs to the vendor's test board.
