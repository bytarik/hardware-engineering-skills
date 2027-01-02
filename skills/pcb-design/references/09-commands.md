# 09 — Command Reference

`<S>` is the folder that contains `SKILL.md`. Every script answers `--help`, needs only Python 3.10+, and returns `0` clean, `1` violation, `2` could not be checked. **`2` is never a pass.**

## Table of Contents
- [0. Whole project: scan, one command, ledgers](#0-whole-project-scan-one-command-ledgers)
- [1. Gates, evidence, release manifest](#1-gates-evidence-release-manifest)
- [2. Calculators](#2-calculators)
- [3. Whole-board calculation (board graph)](#3-whole-board-calculation-board-graph)
- [4. Connections against your intent](#4-connections-against-your-intent)
- [5. Schematic screening without a list](#5-schematic-screening-without-a-list)
- [6. Layout, DRC, Gerber, BOM, CPL, assembly, datasheets](#6-layout-drc-gerber-bom-cpl-assembly-datasheets)
- [7. After changing this skill](#7-after-changing-this-skill)

## 0. Whole project: scan, one command, ledgers

```bash
python3 -B <S>/scripts/project_scan.py <folder> --out design/intake.json --md design/intake.md
python3 -B <S>/scripts/project_scan.py <folder> --board main.kicad_pcb --out design/intake.json --require-read  # 2 while a file is unread
python3 -B <S>/scripts/run_checks.py <folder> --out design/gates/checks          # netlist, ERC, DRC, strict DRC, wiring, and every ledger that exists
python3 -B <S>/scripts/ledger.py draft design/gates/netlist.xml --out design/ledger.json
python3 -B <S>/scripts/ledger.py check design/ledger.json design/gates/netlist.xml --texts design/datasheets --graph design/board-graph.json
python3 -B <S>/scripts/ledger.py diff design/baseline.xml design/gates/netlist.xml --plan design/change-plan.json
python3 -B <S>/scripts/ledger.py accept design/ledger.json design/gates/netlist.xml U4.12 U4.13 --because "10k to GND now holds EN low in reset"  # after reading them again
```

`run_checks.py <folder>` looks for `board-graph.json`, `ledger.json`, `intent.json`, `baseline.xml`, `baseline.kicad_pcb`, and `change-plan.json` in `design/`, and for datasheets in `design/datasheets/`, `datasheets/`, or `docs/datasheets/`.

- **Several boards in one folder:** each gets the whole round (up to six; more need `--board`). Connectors that carry the same nets on two boards are found and compared pin by pin (`MATES`, `mate-names`, `mate-ground`).
- **A board in the making:** `STAGE` says whether it is placed, partly routed, or routed, and `NEXT` what comes first. Open connections are normal then; every other line is not. A `.kicad_pcb` can be given in place of the folder.
- **A file from a newer KiCad, or no `kicad-cli`:** the wiring is checked from the board file. The report says so, because changes in the schematic that are not on the board yet are not in it.
- `NOT DONE` could have been checked and was not: no `kicad-cli`, no report from it, no board graph, no ledger. The exit code is then 2.
- `NOT CHECKED` is what no script judges. It is for you to answer and does not change the exit code.
- The second DRC and ERC raise the rules against shorts, bad holes, and open pins that were ignored, turned into warnings, lowered, or excluded. Exceptions in `.kicad_dru` stay in force and are listed as `rule-exception`: read their conditions.

**Ledger fields:** `quote` must stand in the datasheet text, `page` is for the reader and is not checked. `source` names another document when the proof is not in the datasheet of the part, for example `"source": "AN2606.pdf"`. A `quotes-not-checked` or `tolerance-without-quote` line keeps the ledger open (exit code 2).

**Change plan:** `{"changes": [{"id": "1", "why": "RE and DE float in reset", "parts": ["R48"], "expect": {"R48": "10k", "R48.2": "GND"}}]}`. Without `expect` a new part with the wrong value or on the wrong rail counts as planned. A change of copper alone goes under `layout` with the parts or nets it may touch: `{"id": "2", "why": "C39 closer to U3", "layout": ["C39"]}`. With `design/baseline.kicad_pcb` in place, every other part that moved and every other net with new copper (ground excepted) is a violation, and without a plan the check is not done.

## 1. Gates, evidence, release manifest

```bash
python3 -B <S>/scripts/gate_state.py init <project> --name "Board Name" --rev "0.1"
python3 -B <S>/scripts/gate_state.py status <project>
python3 -B <S>/scripts/gate_state.py record <project> phase0_requirements --status PASS --evidence design/gates/phase-00.md --designer team --reviewer reviewer --note "Summary"
python3 -B <S>/scripts/gate_state.py record <project> phase10_bench_bringup --status NA --reviewer reviewer --note "Design only; board will not be fabricated"  # NA allowed only on phase7 and phase10
python3 -B <S>/scripts/gate_state.py verify-evidence <project>
python3 -B <S>/scripts/gate_state.py invalidate <project> --change part --reason "MOSFET changed"
python3 -B <S>/scripts/gate_state.py manifest <project> --rev "0.8" --new-rev --files release/gerbers.zip release/bom.csv release/cpl.csv --firmware-file fw/app.bin --strict
python3 -B <S>/scripts/gate_state.py verify-manifest <project>
```

## 2. Calculators

```bash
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
```

## 3. Whole-board calculation (board graph)

```bash
python3 -B <S>/scripts/board_graph.py draft design/gates/netlist.xml --out design/board-graph.json
python3 -B <S>/scripts/board_graph.py import-blocks design/blocks.json design/gates/netlist.xml --out design/board-graph.json  # only for files of the older block workbook
python3 -B <S>/scripts/board_graph.py check design/board-graph.json design/gates/netlist.xml --board board.kicad_pcb --strict
```

## 4. Connections against your intent

```bash
python3 -B <S>/scripts/intent_check.py design/intent.json design/gates/netlist.xml
```

## 5. Schematic screening without a list

```bash
python3 -B <S>/scripts/netlist_rules.py netlist.xml --rails design/rails.json --bom release/bom.csv --mate daughter.xml J1:J2
```

## 6. Layout, DRC, Gerber, BOM, CPL, assembly, datasheets

```bash
python3 -B <S>/scripts/pcb_audit.py proximity board.kicad_pcb design/proximity.json
python3 -B <S>/scripts/pcb_audit.py mounting-holes board.kicad_pcb  # washer from the screw size in the footprint name; --radius-mm to set it
python3 -B <S>/scripts/pcb_audit.py density board.kicad_pcb --grid-mm 10
python3 -B <S>/scripts/pcb_audit.py trace-drop board.kicad_pcb design/trace-drop.json --oz 1.0 --temp-c 60
python3 -B <S>/scripts/pcb_audit.py board-mate main.kicad_pcb daughter.kicad_pcb --dx 112 --dy 90 --pairs J1:J2,J3:J4
python3 -B <S>/scripts/pcb_audit.py decoupling board.kicad_pcb --netlist netlist.xml --max-mm 5  # also each crystal: a question above 10 mm, a violation above 20 (--crystal-mm)
python3 -B <S>/scripts/pcb_audit.py progress board.kicad_pcb --netlist netlist.xml     # placed, partly routed, or routed, and what comes next
python3 -B <S>/scripts/pcb_audit.py parity board.kicad_pcb netlist.xml                 # the same pads joined as in the schematic, whatever the nets are called
python3 -B <S>/scripts/pcb_audit.py netlist board.kicad_pcb --out from-board.xml       # netlist without kicad-cli
python3 -B <S>/scripts/pcb_audit.py assembly-limits board.kicad_pcb --min-board 70x70 --rail-mm 5 --fiducial-edge-mm 3.35  # use YOUR assembler's limits
python3 -B <S>/scripts/pcb_audit.py via-budget board.kicad_pcb --critical "ESTOP|FAULT|ENABLE" --max-critical 8
python3 -B <S>/scripts/pcb_audit.py esd-ground board.kicad_pcb --refs D1,D2,U7
python3 -B <S>/scripts/pcb_audit.py noisy-plane board.kicad_pcb --noisy "VBUS|SW" --victims "SCK|CS|ADC"
python3 -B <S>/scripts/pcb_audit.py return-path board.kicad_pcb --nets "CLK|SCK|USB|PWM" --max-extra-mm 6  # without --nets: review list only
python3 -B <S>/scripts/pcb_audit.py layout-diff accepted.kicad_pcb board.kicad_pcb --nets "SW|GATE|SENSE"  # after every re-route; TOUCHED lists every net and part that changed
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
```

## 7. After changing this skill

```bash
python3 -B <S>/scripts/run_tests.py
python3 -B <S>/scripts/run_tests.py --mutate bg_checks.py --limit 40  # breaks the script on purpose; every survivor is a line no test protects
```
