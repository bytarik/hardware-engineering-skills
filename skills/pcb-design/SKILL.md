---
name: pcb-design
description: >-
  Deterministic 11-phase (Phase 0-10) engineering skill for end-to-end PCB/PCBA design,
  verification, manufacturing release, and bench bring-up. Use when designing, auditing, or
  releasing schematics, BOM/AVL selection, SPICE/single-fault simulation, stackups, placement,
  routing, EMC/ESD/thermal/HV isolation, BGA/HDI, PDN, EVT-DVT-PVT/NPI, adversarial review,
  Gerber/ODB++/IPC-2581/BOM/CPL packages, or KiCad/EasyEDA Pro/Altium boards. Do not use for
  standalone 3D mechanical CAD, ASIC/FPGA RTL synthesis, commercial unit economics, or general
  software tasks.
license: MIT
compatibility: >-
  Python 3.10+ (stdlib-only scripts; PyYAML optional); KiCad 9/10, EasyEDA Pro, or Altium
  Designer; ngspice (macOS/Linux/Windows)
metadata:
  author: bytarik
  version: "1.2.0"
---

# PCB Design & Verification (`pcb-design`)

The goal is not "it didn't smoke on first power-up", but a physically verified, manufacturing-ready
electronic board (PCB/PCBA) held to a principal hardware engineer and independent adversarial
reviewer bar.

## 1. Mode Selection (Avoid Over-Process)

Do not run all 11 phases on every task; select the mode based on objective risk and scope:

| Mode | Objective Trigger | Path |
|---|---|---|
| **Mode A — Quick / Simple** | Single calculation, part/datasheet question, narrow schematic/PCB review, or low-risk simple board (`<= 2 layers`, `<= 30 V DC`, `<= 2 A`, no mains/BMS/safety/volume production) | Load only the **1–2 relevant references** and `scripts/pcb_calc.py`; do not initialize `gate_state.py`. |
| **Mode B — Revision / Release Gate** | Existing board revision, pre-order audit, Gerber/ODB++/BOM/CPL check, or factory EQ review | If `program-state.json` exists, run `status` (or `invalidate` after changes). If **no state exists, do not auto-`init`** — inventory current artifacts and propose `init`. Do not skip historical phases: record existing artifacts as `PASS`, and audit any phase lacking evidence now. |
| **Mode C — Critical / Production** | Any new or redesigned board exceeding Mode A (`>= 3 layers`, `> 30 V DC / 30 V AC`, `> 2 A continuous`, mains/isolation, Li-ion/BMS, safety function, BGA/HDI, or commercial EVT/DVT/PVT) | Start with `gate_state.py init`; advance **Phase 0 → Phase 10** sequentially with evidence (`PASS` or justified `NA`). |

## 2. Eleven Non-Negotiable Red Lines

1. **Never route on default DRC rules:** Lock a fab-named stackup and design rule file (`.kicad_dru` / EasyEDA / Altium) before drawing a single trace.
2. **`ERC/DRC = 0` is not proof of success:** Do not pass a gate without netlist intent assertions (`must_connect` / `must_not_connect` / `must_be_open`), proximity, current, thermal, and physics checks.
3. **Never calculate in your head:** Use `scripts/pcb_calc.py` or `ngspice` for vias, traces, Kelvin error, corner tolerances, crystals, snubbers, creepage, buck converters, filters, skew, PDN, thermals, and Ott EMC. Boards with a regulator, power switch, or motor stage keep one block workbook (`design/blocks.json`, `scripts/block_check.py`): a part, block, or current path that nobody calculated is reported, not assumed fine.
4. **No evidence means `INCOMPLETE`:** Never assign `PASS` with fabricated pinouts, LCSC codes, or empty files (`gate_state.py` enforces evidence files and reviewers).
5. **Test the measurement tool too:** Inject an intentional fault into every green custom check or test to prove it catches failures. Faults you already know when writing a rule only prove the rule runs; score a check on faults someone else picked, and report its **coverage** next to every "0 violations". Rely on raw Gerber/drill/ODB++/IPC-D-356A rather than 3D renders.
6. **Changes mark downstream gates `BLOCKED`:** Never order boards without running `gate_state.py invalidate` and refreshing `release-manifest.json` SHA-256 hashes.
7. **The designer does not approve their own work:** Critical phases require a fresh independent adversarial reviewer and/or second model (`phase8_adversarial_review` enforces `designer != reviewer`); every suggestion is a claim closed by math, simulation, or datasheet.
8. **Physics over folklore:** For AGND/DGND splits, 4-layer stackups, 3-decade decoupling, copper under inductors, IPC-2152, 90° bends, and `3W`/`3H`, [01-physics-and-myth-filter.md](references/01-physics-and-myth-filter.md) governs.
9. **Remember off-board physical objects:** Check screw washers, metal standoffs, cable lugs, mating plugs, duplicate-keyed connectors, antenna keepouts, MLCC V-cut/flex stress, and 1:1 paper fit prints.
10. **Safety and regulatory boundary:** Flag mains, high voltage, Li-ion/BMS, high-current motor drives, medical, automotive, and export-controlled defense/dual-use hardware for applicable standards and qualified human sign-off; never place orders without explicit approval.
11. **Never settle for static lists — ask, localize, and confirm before advancing:** Treat every vendor, distributor, fabricator, regulator, and standard table in `references/` as a starting baseline, not a closed catalog. Ask for the user's country, target markets, currency/Incoterms, and local supplier preferences whenever missing; actively search for live local/regional firms and national regulations beyond built-in examples; pause at concrete Mode B/C checkpoints (**after Phases 0/1, 3, 8, and 9**) to summarize verified evidence, open gaps, and deeper lookup options, then ask whether coverage is sufficient to advance or whether to dig deeper first. *(Unattended fallback: log gaps and leave the gate `INCOMPLETE`. In Mode A, ask only when location/standards materially change the answer.)*

## 3. Session Start Checklist

At the start of Mode B and C sessions:
1. Check whether the project folder contains optional `RULES.md`, `LESSONS.md`, custom verification scripts, and `design/program-state.json`.
2. If any `*.lck` (KiCad GUI lock) file exists, **never write files directly to disk**; either close the GUI or edit exclusively via IPC/MCP (never mix both).
3. If `program-state.json` exists, run `python3 -B <S>/scripts/gate_state.py status <project>` and resume at the earliest open or `BLOCKED` gate.
4. On any physics or rule conflict, never guess — open [01-physics-and-myth-filter.md](references/01-physics-and-myth-filter.md).
5. Confirm missing project geography, target markets, currency/Incoterms, and local supplier preferences up front; at each major Mode B/C phase boundary, pause to ask whether current evidence and research depth are sufficient to advance or whether to expand further first.

## 4. Eleven-Phase Flow & Conditional Routing Table

Load only the references needed for the active phase. Copy [gate-report-template.md](assets/gate-report-template.md) to `design/gates/phase-NN.md` for each gate.

**Engineering order inside Phases 1–6** (each step uses the result of the one before; go back when a number changes):
1. **Parts:** read the datasheet limits of every power and protection part, with the source table.
2. **Blocks:** split the schematic into input protection, regulators, switches, motor stages, clamps, and loads. Every active part belongs to one block.
3. **Inside each block:** check pin wiring, feedback, and support parts against the datasheet's reference circuit (`intent_check.py`, `netlist_rules.py`).
4. **Currents:** add the loads from the bottom up, continuous and peak. Input current is worst at the lowest input voltage. In a buck, ripple, saturation, switching loss, and minimum on-time are worst at the highest; in a boost, buck-boost, or flyback, inductor and switch current are worst at the lowest. Work both corners.
5. **Calculate each block:** ripple and peak current → current-limit and saturation margin → loss and `T_J` → resonance and stability → noise → clamping and short-circuit energy → single faults. Loss feeds back into input current, so repeat until the numbers settle.
6. **Calculate the whole:** solve all blocks together at the lowest and highest input; power in must equal loads plus losses, and every rail must stay in range.
7. **Verify before layout from another side:** confirm the results that decide the design by a method that shares no formula with the first (simulation, datasheet curve, bench).
8. **Copper:** give every current path and its ground return the width, vias, and area it needs, then judge the routed board against the same numbers.

`scripts/block_check.py` demands the limits of step 1, runs steps 2, 4, and 6 and the closed-form part of step 5, and rejects tracks and vias that are certainly too small for step 8. Only buck and linear regulators are calculated. Pours go to `copper_solver.py`; ground return, other converter types, step 3, and step 7 stay with you.

| Phase | Gate ID | Objective | Read for This Phase | Required Evidence & Tools |
|---|---|---|---|---|
| **0** | `phase0_requirements` | Requirements, safety/regulatory (IEC 62368-1 / 61800-5-1, export control), power sequencing, net table | [02-architecture-parts-schematic-simulation.md](references/02-architecture-parts-schematic-simulation.md), [electrical-net-table.md](assets/electrical-net-table.md) | Filled net table, V/I/altitude/CTI/EMC market, export-control snapshot |
| **1** | `phase1_parts` | Part selection, stock (`>= 3x`), EOL/NRND, EAS@I, reverse-polarity/precharge/I²t/BMS, errata, 4-region cost & AVL | [02-architecture-parts-schematic-simulation.md](references/02-architecture-parts-schematic-simulation.md), [08-global-sourcing-datasheets-and-research.md](references/08-global-sourcing-datasheets-and-research.md) | `datasheet_lookup.py`, distributor quotes (`assembly_prep.py lcsc-check` when assembling at JLCPCB/LCSC) |
| **2** | `phase2_schematic_sim` | Left-to-right schematic, `EN->PGOOD->nRESET`, regulator stability, `intent.json`, `ngspice` + single-fault + USB surge | [02-architecture-parts-schematic-simulation.md](references/02-architecture-parts-schematic-simulation.md), [06-advanced-tricks-and-failure-analysis.md](references/06-advanced-tricks-and-failure-analysis.md), [netlist-intent-schema.md](assets/netlist-intent-schema.md) | `block_check.py`, `intent_check.py` (rc=0), `netlist_rules.py` (screening only), `pcb_calc.py divider/crystal/buck/filter`, `ngspice` log |
| **3** | `phase3_stackup_rules` | Fab-named stackup (`7628`/`2116`/`3313`), inner/outer Cu, BGA/HDI/IPC-4761 Type VII, IPC-6012 Class 2/3, rule lock | [03-stackup-placement-power-routing.md](references/03-stackup-placement-power-routing.md), [01-physics-and-myth-filter.md](references/01-physics-and-myth-filter.md), [07-motherboard-npi-manufacturing-ci.md](references/07-motherboard-npi-manufacturing-ci.md) | Stackup + locked rule file (`.kicad_dru`/EasyEDA/Altium), sentinel rule test |
| **4** | `phase4_placement_mech` | Placement (80% of quality), proximity (`<= 2 mm`), density, screw/washer (M4: `>= 5 mm`), lugs, antenna keepout, MLCC flex, vibration | [03-stackup-placement-power-routing.md](references/03-stackup-placement-power-routing.md), [electrical-net-table.md](assets/electrical-net-table.md), [proximity-resistance-schema.md](assets/proximity-resistance-schema.md) | `pcb_audit.py proximity/decoupling/mounting-holes/density/board-mate/assembly-limits`, lug/vib check, 2D plot |
| **5** | `phase5_power_thermal` | Solid GND, solid/relief, thermal vias, **PDN `Z_target` / Remote Sense**, islands/necks, `T_J/R_theta`, NTC placement | [03-stackup-placement-power-routing.md](references/03-stackup-placement-power-routing.md), [01-physics-and-myth-filter.md](references/01-physics-and-myth-filter.md), [07-motherboard-npi-manufacturing-ci.md](references/07-motherboard-npi-manufacturing-ci.md) | `pcb_calc.py via/trace/therm/pdn`, `pcb_audit.py trace-drop` (tracks) or `copper_solver.py` (pours), island/neck/thermal audit |
| **6** | `phase6_routing_physics` | 5-step routing order, vialess gates, Kelvin, diff skew + package flight-time, PCIe/DDR, `input.sha256` | [03-stackup-placement-power-routing.md](references/03-stackup-placement-power-routing.md), [06-advanced-tricks-and-failure-analysis.md](references/06-advanced-tricks-and-failure-analysis.md), [07-motherboard-npi-manufacturing-ci.md](references/07-motherboard-npi-manufacturing-ci.md) | `pcb_calc.py kelvin/stub/skew`, `pcb_audit.py via-budget/noisy-plane/return-path/layout-diff`, `input.sha256`, DRC summary incl. warnings |
| **7** | `phase7_emc_esd` | 18-category / 44-rule EMC, FCC/CISPR 32 + IEC 61000-4-x, 2-stage TVS, Y-cap/chassis, HV creepage/slots/conformal coat | [04-emc-adversarial-fab-bringup.md](references/04-emc-adversarial-fab-bringup.md), [01-physics-and-myth-filter.md](references/01-physics-and-myth-filter.md), [06-advanced-tricks-and-failure-analysis.md](references/06-advanced-tricks-and-failure-analysis.md) | `pcb_calc.py emc/snubber/creepage`, `pcb_audit.py esd-ground`, EMC pre-screen, TVS & HV table |
| **8** | `phase8_adversarial_review` | Fresh independent adversarial review (`designer != reviewer`), second-model critique, mutation tests, raw Gerber/drill | [04-emc-adversarial-fab-bringup.md](references/04-emc-adversarial-fab-bringup.md), [05-eda-pitfalls-and-tooling.md](references/05-eda-pitfalls-and-tooling.md), [08-global-sourcing-datasheets-and-research.md](references/08-global-sourcing-datasheets-and-research.md) | Reviewer log, closure proof, 2nd pass, mutation evidence |
| **9** | `phase9_fab_package` | Refill + KiCad 9 DRC flags, ODB++/IPC-2581/IPC-D-356A, **CPL mm `--exclude-dnp`**, mask dam **>= 80–100 µm**, DFT/SPI/AOI/AXI, NPI/CI, SHA-256 manifest | [04-emc-adversarial-fab-bringup.md](references/04-emc-adversarial-fab-bringup.md), [05-eda-pitfalls-and-tooling.md](references/05-eda-pitfalls-and-tooling.md), [07-motherboard-npi-manufacturing-ci.md](references/07-motherboard-npi-manufacturing-ci.md) | `drc_audit.py drc/gerber-match/bom-cpl-match`, `gerber_audit.py open-vias`, `assembly_prep.py cpl-fix`, `gate_state.py manifest --strict` |
| **10** | `phase10_bench_bringup` | Virtual board/Unicorn *(bare-HW sub-item `NA`)* + bench bring-up (1a DMM → 1b 250/500/1000 VDC → **1c Hi-Pot/PE/leakage** → **6b double-pulse/SOA** → thermal equilibrium) | [04-emc-adversarial-fab-bringup.md](references/04-emc-adversarial-fab-bringup.md), [06-advanced-tricks-and-failure-analysis.md](references/06-advanced-tricks-and-failure-analysis.md), [bench-bringup-checklist.md](assets/bench-bringup-checklist.md) | Filled bench table + `pcb_calc.py reliability/therm` + virtual board/`NA` |

## 5. Reference & Asset Map

- **References (`references/`):** `01` physics/myth filter | `02` architecture/parts/schematic/sim | `03` stackup/placement/power/routing | `04` EMC/adversarial/fab/bring-up | `05` EDA pitfalls, tooling & cross-EDA map | `06` advanced tricks & failure analysis | `07` motherboard NPI/HDI/QA/CI-CD | `08` 4-region sourcing, canonical datasheets, search ladder & post-mortems.
- **Templates (`assets/`):** `electrical-net-table.md`, `gate-report-template.md`, `netlist-intent-schema.md`, `proximity-resistance-schema.md`, `checks-schema.md`, `blocks-schema.md`, `board-graph-schema.md`, `bench-bringup-checklist.md`.

## 6. Quick Commands (`<S>` = directory containing this `SKILL.md`)

```bash
# Gate state machine, evidence verification, and SHA-256 release manifest
python3 -B <S>/scripts/gate_state.py init <project> --name "Board Name" --rev "0.1"
python3 -B <S>/scripts/gate_state.py status <project>
python3 -B <S>/scripts/gate_state.py record <project> phase0_requirements --status PASS --evidence design/gates/phase-00.md --designer team --reviewer reviewer --note "Summary"
python3 -B <S>/scripts/gate_state.py record <project> phase10_bench_bringup --status NA --reviewer reviewer --note "Design only; board will not be fabricated"  # NA allowed only on phase7 and phase10
python3 -B <S>/scripts/gate_state.py verify-evidence <project>
python3 -B <S>/scripts/gate_state.py invalidate <project> --change part --reason "MOSFET changed"
python3 -B <S>/scripts/gate_state.py manifest <project> --rev "0.8" --new-rev --files release/gerbers.zip release/bom.csv release/cpl.csv --firmware-file fw/app.bin --strict
python3 -B <S>/scripts/gate_state.py verify-manifest <project>

# 15 deterministic physics, EMC, safety, PDN, and SI calculators
python3 -B <S>/scripts/pcb_calc.py via --drill 0.3 --plating-um 18 --dt 40 --current 26
python3 -B <S>/scripts/pcb_calc.py trace --width-mm 1.0 --oz 1.0 --length-mm 50 --current 3.0 --safety 1.5 --over-plane
python3 -B <S>/scripts/pcb_calc.py kelvin --shunt-mohm 20 --shared-trace-mohm 24 --limit-a 10.8
python3 -B <S>/scripts/pcb_calc.py emc --standard cispr32-b --freq-mhz 100 --loop-cm2 1.0 --current-ma 50 --cable-m 1.0 --icm-ua 5 --dist-m 3
python3 -B <S>/scripts/pcb_calc.py divider --r1 45300 --r2 10000 --vref 0.6 --r-tol 0.01 --vref-tol 0.02 --mode buck
python3 -B <S>/scripts/pcb_calc.py crystal --cl-pf 12 --cstray-pf 3 --esr-ohm 60 --gm-ma-v 10 --freq-mhz 16 --c0-pf 3 --vpp 1.8 --cprobe-pf 1.0 --dl-max-uw 100
python3 -B <S>/scripts/pcb_calc.py stub --stub-mm 1.4 --dk 4.2
python3 -B <S>/scripts/pcb_calc.py snubber --f0-mhz 45 --ctest-pf 470 --vbus 48 --fsw-khz 20
python3 -B <S>/scripts/pcb_calc.py reliability --l0-hours 5000 --t0-c 105 --t-op-c 75 --t-top-c 82 --psi-jt 1.2 --power-w 4.5
python3 -B <S>/scripts/pcb_calc.py creepage --v-rms 250 --u-imp-kv 2.5 --pd 2 --cti-group IIIa --insulation reinforced --altitude-m 4000 --slot-mm 1.0  # add --dc for DC input
python3 -B <S>/scripts/pcb_calc.py therm --power-w 6.0 --ta-c 45 --rth-jc 1.2 --rth-cs 0.5 --rth-sa 4.0 --tj-max-c 150
python3 -B <S>/scripts/pcb_calc.py buck --vin 24 --vout 5 --iout 3 --fsw-khz 500 --ripple-ratio 0.3 --vripple-mv 30
python3 -B <S>/scripts/pcb_calc.py filter --mode lc --l-uh 4.7 --c-uf 22 --r-ohm 0.05 --vin 24 --pin-w 15
python3 -B <S>/scripts/pcb_calc.py skew --dk-eff 3.8 --skew-ps 25
python3 -B <S>/scripts/pcb_calc.py pdn --vdd 1.0 --ripple-pct 3.0 --i-trans 15 --f-max-mhz 100

# Unified board graph: node/pin limits -> block contracts -> C1..C7 (MNA, back-feed, ngspice, electro-thermal, PCB back-annotation, FMEA; schema: assets/board-graph-schema.md)
python3 -B <S>/scripts/board_graph.py draft design/gates/netlist.xml --out design/board-graph.json
python3 -B <S>/scripts/board_graph.py import-blocks design/blocks.json design/gates/netlist.xml --out design/board-graph.json
python3 -B <S>/scripts/board_graph.py check design/board-graph.json design/gates/netlist.xml --board board.kicad_pcb --strict

# Block workbook: part limits -> blocks -> current tree -> calculations -> copper paths (schema: assets/blocks-schema.md)
python3 -B <S>/scripts/block_check.py draft design/gates/netlist.xml --out design/blocks.json  # then fill every null from the datasheet
python3 -B <S>/scripts/block_check.py check design/blocks.json design/gates/netlist.xml --board board.kicad_pcb --write-copper design/copper.json

# Schematic intent vs exported KiCad XML netlist (0 clean, 1 violation, 2 uncheckable)
python3 -B <S>/scripts/intent_check.py design/intent.json design/gates/netlist.xml

# List-free schematic screening (experimental: 0 violations is NOT a pass; coverage is printed)
python3 -B <S>/scripts/netlist_rules.py netlist.xml --rails design/rails.json --bom release/bom.csv --mate daughter.xml J1:J2

# Board-independent KiCad geometry, DRC/Gerber/BOM-CPL, and JLCPCB assembly checks
python3 -B <S>/scripts/pcb_audit.py proximity board.kicad_pcb design/proximity.json
python3 -B <S>/scripts/pcb_audit.py mounting-holes board.kicad_pcb --radius-mm 5.0
python3 -B <S>/scripts/pcb_audit.py density board.kicad_pcb --grid-mm 10
python3 -B <S>/scripts/pcb_audit.py trace-drop board.kicad_pcb design/trace-drop.json --oz 1.0 --temp-c 60
python3 -B <S>/scripts/pcb_audit.py board-mate main.kicad_pcb daughter.kicad_pcb --dx 112 --dy 90 --pairs J1:J2,J3:J4
python3 -B <S>/scripts/pcb_audit.py decoupling board.kicad_pcb --netlist netlist.xml --max-mm 5
python3 -B <S>/scripts/pcb_audit.py assembly-limits board.kicad_pcb --min-board 70x70 --rail-mm 5 --fiducial-edge-mm 3.35  # use YOUR assembler's limits
python3 -B <S>/scripts/pcb_audit.py via-budget board.kicad_pcb --critical "ESTOP|FAULT|ENABLE" --max-critical 8
python3 -B <S>/scripts/pcb_audit.py esd-ground board.kicad_pcb --refs D1,D2,U7
python3 -B <S>/scripts/pcb_audit.py noisy-plane board.kicad_pcb --noisy "VBUS|SW" --victims "SCK|CS|ADC"
python3 -B <S>/scripts/pcb_audit.py return-path board.kicad_pcb --nets "CLK|SCK|USB|PWM" --max-extra-mm 6  # without --nets: review list only
python3 -B <S>/scripts/pcb_audit.py layout-diff accepted.kicad_pcb board.kicad_pcb --nets "SW|GATE|SENSE"  # after every re-route
python3 -B <S>/scripts/copper_solver.py board.kicad_pcb design/copper.json --outer-oz 2 --inner-oz 1  # experimental, pours + vias
python3 -B <S>/scripts/gerber_audit.py open-vias release/gerbers.zip
python3 -B <S>/scripts/run_checks.py design/checks.json --out design/gates/checks  # all of the above in parallel -> JSON + SARIF
python3 -B <S>/scripts/drc_audit.py drc design/gates/drc.json
python3 -B <S>/scripts/drc_audit.py gerber-match board.kicad_pcb release/gerbers.zip
python3 -B <S>/scripts/drc_audit.py bom-cpl-match release/bom.csv release/cpl.csv --hand-solder release/hand-solder.csv
python3 -B <S>/scripts/assembly_prep.py cpl-fix release/pos-kicad.csv --out release/cpl.csv --pcb board.kicad_pcb --orientation-out release/orientation-check.csv
python3 -B <S>/scripts/assembly_prep.py lcsc-check release/bom.csv --qty 100
python3 -B <S>/scripts/datasheet_lookup.py urls STM32G473VET6 --country "Brazil" --extra-site "localdist=https://example.com/search?q={mpn}"
python3 -B <S>/scripts/datasheet_lookup.py bom-plan release/bom.csv --top 25 --country "Germany" --out design/lookup-plan.md

# After modifying this skill: regression tests + package validation
python3 -B <S>/scripts/run_tests.py
python3 -B <S>/scripts/run_tests.py --mutate block_check.py --limit 40  # breaks the script on purpose; every survivor is a line no test protects
```

## 7. Invalidation Summary (Suffix-Closed)

- `requirements` → Phase 0–10 | `part` → Phase 1–10 | `netlist` → Phase 2–10 | `stackup` → Phase 3–10 | `placement` → Phase 4–10
- `power_thermal` → Phase 5–10 | `routing` → Phase 6–10 | `bom` / `cpl` / `browser_placement` / `stock_price` → Phase 9–10 *(if an MPN changed, use `--change part`!)*

Details, cross-EDA mapping, and `verify-manifest` guarantees: [05-eda-pitfalls-and-tooling.md](references/05-eda-pitfalls-and-tooling.md).
