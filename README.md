# Hardware Engineering Skills

**Let your AI agent check a circuit board with calculations instead of opinions.**

![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
![Python: 3.10+ stdlib](https://img.shields.io/badge/python-3.10%2B%20stdlib--only-green.svg)
![Spec: Agent Skills](https://img.shields.io/badge/spec-agentskills.io-orange.svg)
[![CI](https://github.com/bytarik/hardware-engineering-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/bytarik/hardware-engineering-skills/actions/workflows/ci.yml)
[![Listed in Awesome Agent Skills](https://sagargupta.online/awesome-skills/badge.svg)](https://github.com/Sagargupta16/awesome-skills)

Ask an AI model to review a schematic and it will say something plausible. The `pcb-design` skill makes it read your KiCad netlist, calculate voltages, currents, and heat, and show the number that breaks a limit. A second skill covers cost, sourcing, and compliance of a product. Both work with Claude Code, Codex, Gemini CLI, and other agents that read the [Agent Skills format](https://agentskills.io), and every script also runs on its own. Python 3.10+, nothing to `pip install`.

```bash
npx skills add bytarik/hardware-engineering-skills
```

Then ask your agent: *"Use pcb-design to review this KiCad board."*

**On this page:** [where to start](#where-to-start) · [example](#example-three-wrong-resistors) · [whole project](#one-command-for-a-whole-project) · [how well it finds faults](#how-well-does-it-find-faults) · [what is inside](#what-is-inside) · [scripts](#use-the-scripts-directly) · [limits](#limits)

## Where to start

All scripts named here are in `skills/pcb-design/scripts/`.

| You have | Ask your agent, or run it yourself | You get |
|---|---|---|
| A KiCad project, finished or half drawn | *"Review this board"*, or `run_checks.py <folder>` | Wiring, ERC, DRC, decoupling, and a list of what nobody checked |
| Only a netlist | `netlist_rules.py netlist.xml` | Wiring mistakes, without any other input |
| A regulator, motor stage, or power switch to judge | *"Calculate the power blocks"*, or `board_graph.py draft netlist.xml`, fill in the limits, `board_graph.py check` | Voltages, currents, heat, and margins, with the numbers that fail |
| One question ("is this via enough for 5 A?") | `pcb_calc.py via --drill 0.3 --current 5` | One calculation |
| A change to an existing board | *"Check my revision against the plan"*, or `run_checks.py <folder>` with the old netlist, the old board, and `change-plan.json` in `design/` | What changed in netlist and copper, and what of it nobody planned |
| Gerber, BOM, and CPL files before an order | *"Check the release files"*, or `drc_audit.py gerber-match` and `bom-cpl-match`, `gerber_audit.py` | Gerbers that do not belong to the board, parts missing in one list, open vias in pads |
| A new board to design | *"Design a board that ..."* | Quick checks for a simple low-voltage board, 11 phases with evidence for a critical one |
| A product, not only a board | *"Use hardware-product-engineering to ..."* | Market and review research, parts quotes, cost and margin, which rules apply, firmware and factory checks |

Files of KiCad 5 to 10 are read directly. ERC and DRC need a `kicad-cli` (9 or 10) that is not older than the project. For EasyEDA Pro and Altium, use the calculators and the review guide, and the wiring checks if you can export a netlist as KiCad XML.

## Example: three wrong resistors

The repository has a [small example board](examples/load-switch): 12-24 V in, a 5 V buck, a switched radio supply, and an infrared LED. Three resistors have the wrong value, which an electrical rules check cannot see.

```bash
git clone https://github.com/bytarik/hardware-engineering-skills && cd hardware-engineering-skills
python3 skills/pcb-design/scripts/board_graph.py check examples/load-switch/board-graph.json examples/load-switch/netlist.xml
```

```text
VIOLATION [gate-drive]    Q1 gets 0.44 to 0.49 V between gate and source through R4, below its 1.3 V threshold; it stays off
VIOLATION [led-peak]      D2 pulse current through R6: 0.872 A > 0.5 A (174%)
VIOLATION [resistor-heat] R6 in the LED string: 0.358 W > 0.25 W (143%)
REVIEW    [fmea-fb-open-overvoltage] single fault (R1 open or R2 short) drives +5V toward 24.5 V -> exceeds C2, C3 (10V cap)
GRAPH VERDICT (rc=1): violations=3
```

Swap `R3` and `R4`, make `R6` 15 ohm, and it returns 0; what is only a question (`REVIEW`) stays listed. (`ngspice` comes with KiCad and is used for a second opinion; without it, add `--allow-no-spice`.)

## One command for a whole project

```bash
python3 skills/pcb-design/scripts/run_checks.py path/to/kicad-project
```

It finds the boards and every sheet, compares schematic, layout, and netlist, and runs ERC and DRC. If the project had switched off, lowered, or hidden rules against shorts, bad holes, or open pins, it runs **both once more on a copy with those rules back on**. It ends with a list of what was not done. Until the power blocks (`board-graph.json`) and the pins (`ledger.json`) have been gone through, that list is not empty, and the exit code is 2, not 0.

That second DRC was added after reading about a real failure. Version 0.4.0 of a public 100 A battery board ([LibreSolar BMS C1](https://github.com/LibreSolar/bms-c1)) had copper 0.1 mm from a locating hole, and DRC said nothing because its copper-to-hole rule was 0. In one user's batch [that hole was plated and shorted 3.3 V to ground](https://github.com/LibreSolar/bms-c1/issues/55):

```text
REVIEW  [weak-rule] copper to hole (min_hole_clearance) is 0, so DRC does not test it
[ERROR] hole_clearance (151.53, 107.89): hole clearance 0.2000 mm; actual 0.1050 mm
```

## How well does it find faults?

Measured blind. People who write a checker always find the faults they thought of, so AI models in fresh sessions that were told nothing about the tool (two different ones in rounds 1 and 2, one of them from round 3 on) picked realistic design faults for four boards. The code was frozen by hash before each round, and the faults were applied one at a time. What was added after a round is not in its score.

| Round | Faults found | False violations on the untouched boards |
|---|---|---|
| 1 | 19 of 39 (49 %) | 0 |
| 2, after closing the gaps of round 1 | 26 of 38 (68 %) | 0 * |
| 3, after closing the gaps of round 2 | 14 of 19 (74 %) | 0 * |
| 4, **a new board**, described by somebody else | 8 of 20 (40 %) | 0 |
| 5, same board, after closing the gaps of round 4; its limits and formulas were added by someone who had seen the faults of round 4 | 17 of 20 (85 %) | 0 |
| 6, **a new board**, described from datasheets by the developer of the tool, before the faults were picked | 15 of 20 (75 %) | 0 |

**How to read this**

- **On your first board, expect something between rounds 4 and 6.** They are the first tries on boards that came after the rules had grown. They differ in the board, in who wrote the description, and in the rules added between them, which cannot be told apart. Every limit and formula you enter helps.
- **Later rounds on the same board flatter the tool,** because pickers like the same faults. On kinds of faults that no earlier round on that board had contained, it found 7 of 11, 1 of 3, and 3 of 5 (rounds 2, 3, 5). In round 6 it found 3 of 7 kinds that no round on any board had contained; the goal had been half.
- **It still misses faults, and a clean result is not a guarantee.** It does not judge comparator polarity, AC-coupling values, or control-loop stability, and it is only as good as the datasheet values it is given. Of the five faults that round 6 did not find, one was reported as "could not be solved"; the other four have rules now, which no blind round has tested yet.
- **What it could not judge is never a pass.** A missing datasheet limit, a power part nobody calculated, and an unanswered question return `MISSING` and exit code 2. Things it could only judge in part are listed as `REVIEW`; they do not change the exit code unless you add `--strict`.

Method, every fault, and every miss: [BLIND-TRIALS.md](BLIND-TRIALS.md). It also has a [comparison with the faults that users of a public board reported](BLIND-TRIALS.md#a-public-board-against-its-own-history) and the [false alarms on 82 public designs](BLIND-TRIALS.md#public-boards-false-alarms-and-planted-faults). The rules were tuned on those designs, so that is no blind test: 133 violation lines with version 1.3.0, 22 with 1.3.1.

\* Plus one violation that is real and that nobody had planted: a current-limit resistor chosen from the typical curve, so the worst-case switch trips 6 % below the planned load.

## What is inside

| Skill | Use it for |
|---|---|
| [`pcb-design`](skills/pcb-design/SKILL.md) `1.3.1` | Reviewing or designing a board: wiring, power, heat, layout, EMC and ESD, fabrication files, bring-up. 11 phases for a critical board, one script for a quick question. |
| [`hardware-product-engineering`](skills/hardware-product-engineering/SKILL.md) `1.0.0` | Turning a board into a product: market and review research, licences and regulation, multi-region BOM quotes, unit economics, firmware and factory checks. |

Three things the agent is told to do differently:

1. **A check that could not run has not passed.** Low coverage and empty inputs are reported as not done.
2. **Blocks first, then the whole board,** at the lowest and the highest input voltage.
3. **The designer does not approve their own work.** Critical gates need a second reader and evidence files with hashes.

## Use the scripts directly

Through an agent, the agent fills `board-graph.json` from your datasheets and parts list. By hand, start with `netlist_rules.py`, which needs nothing but the netlist, or calculate a single block with `--block NAME`. Exit codes: `0` clean, `1` violation, `2` something is missing; `--strict` also returns `2` for open `REVIEW` lines and assumptions nobody accepted.

```bash
S=skills/pcb-design/scripts
kicad-cli sch export netlist --format kicadxml -o netlist.xml board.kicad_sch

python3 $S/project_scan.py path/to/project --md intake.md                # every board, sheet, and rule; what does not fit together
python3 $S/ledger.py draft netlist.xml --out ledger.json                 # every pin to read, with reason and datasheet quote
python3 $S/ledger.py diff old.xml new.xml                                # what a revision really changed
python3 $S/netlist_rules.py netlist.xml                                   # wiring mistakes, no other input
python3 $S/board_graph.py draft netlist.xml --out board-graph.json        # finds regulators, fuses, loads; you fill in the limits
python3 $S/board_graph.py check board-graph.json netlist.xml --board board.kicad_pcb

python3 $S/pcb_calc.py via --drill 0.3 --plating-um 18 --dt 40 --current 26
python3 $S/drc_audit.py gerber-match board.kicad_pcb gerbers.zip
```

All commands: [09-commands.md](skills/pcb-design/references/09-commands.md).

<details>
<summary><b>All scripts of <code>pcb-design</code></b></summary>

| Script | Purpose |
|---|---|
| `project_scan.py` | Inventory of a project folder, scattered ones included: several boards, sheet tree with reused and missing sheets, schematic against layout and netlist, switched-off design rules, stale parts lists, notes that contradict the stackup, and a reading list that reopens when a file changes |
| `ledger.py` | One entry per pin with reason and datasheet quote (quotes are looked up in the text, and pins reopen when the circuit beside them changes), and the real difference between two netlists against a change plan |
| `gate_state.py` | 11-phase gate state machine with suffix-closed invalidation, evidence hashes, independent-reviewer enforcement, and SHA-256 release manifests |
| `pcb_calc.py` | 15 deterministic calculators: `via`, `trace`, `kelvin`, `emc`, `divider`, `crystal`, `stub`, `snubber`, `reliability`, `creepage`, `therm`, `buck`, `filter`, `skew`, `pdn` |
| `intent_check.py` | Verifies KiCad XML netlists against `must_connect` / `must_not_connect` / `must_be_open` intent assertions or flat pin maps |
| `drc_audit.py` | Summarizes KiCad DRC/ERC JSON (never trusting raw exit code 5), runs PCB-vs-Gerber line-by-line matching (`gerber-match`), and checks 1:1 `bom-cpl-match` |
| `pcb_audit.py` | Zero-`pcbnew` streaming `.kicad_pcb` auditor: `proximity`, `mounting-holes`, `density` (including inverted inner-corner arcs), `trace-drop` (Dijkstra), `board-mate`, `decoupling` (and how far a crystal is from its chip), `assembly-limits`, `via-budget`, `esd-ground`, `noisy-plane`, `return-path`, `layout-diff` (what a re-route silently changed), `progress` (what is unplaced or unrouted), `parity` (is the board still joined like the schematic), and `netlist` (a netlist out of a board file) |
| `gerber_audit.py` | Finds unmasked vias inside soldered pads in the released Gerber X2 + Excellon package and rates them by hole/solder volume |
| `netlist_rules.py` | Finds wiring mistakes with no input but the netlist: reversed diodes and FETs, open gates, chips without a supply, swapped buses, USB data lines and CC, SPI data lines, electrolytic capacitors the wrong way round, bootstrap, floating enable pins, plugs that do not fit the other board, and voltage limits. Prints its coverage. It sees wiring, not values or heat, so it does not replace `intent_check.py` |
| `copper_solver.py` | Current flow in pours, tracks, and vias: voltage drop, the hardest-working via, and local current density, with a grid error band |
| `board_graph.py` (+ `bg_checks.py`, `bg_design.py`, `bg_physics.py`, `bg_postlayout.py`) | Solves the whole board from netlist, datasheet limits, and layout: rail voltages and currents, part stress, pin levels and back-feed, ripple, temperature, copper, voltage spacing, and single faults. Repeats your own hand calculations, stored as formulas, whenever a part changes. Cross-checked with `ngspice`. [What goes in](skills/pcb-design/assets/board-graph-schema.md) |
| `run_checks.py` | Checks a project folder without a config, strict DRC included: one board or several, finished or half drawn (it says what stage it is in and what comes next), KiCad 5 to 10. Or runs a JSON list of checks; one verdict plus JSON and SARIF reports |
| `assembly_prep.py` | JLCPCB `cpl-fix` (rotation/centroid offset, orientation audit CSV, inch-scale trap rejection) and `lcsc-check` (live API or `--mock-json`) |
| `datasheet_lookup.py` | Offline canonical OCM datasheet/errata/PCN URL builder & 4-region distributor/search-query generator (`urls` and `bom-plan`) |
| `validate_skill.py` | Validates Agent Skills frontmatter, symlinks, balanced Markdown links, single-level references, placeholders, Python syntax, and executable bits |
| `run_tests.py` | Regression test suite with hand-computed numerical assertions and adversarial gate-security tests |

</details>

<details>
<summary><b>All scripts of <code>hardware-product-engineering</code></b></summary>

| Script | Purpose |
|---|---|
| `unit_economics.py` | Currency-agnostic landed cost, volume amortization, gross margin, distributor discount, net contribution (commission/shipping/RMA/cloud), FX shock, and break-even calculator |
| `bom_triangulate.py` | Multi-region BOM quote triangulator: normalizes Incoterms (`EXW`/`FOB`/`CIF`/`DDP`), excludes out-of-stock ghost listings, checks ECIA authorized channels, stock, staleness, and inflation |
| `review_packet.py` | Builds source-embedded adversarial review packets (`{file:...}` with path-traversal protection and opt-in `{cmd:...}`) and appends audit logs |
| `validate_skill.py` | Self-contained skill package validator |
| `run_tests.py` | Regression test suite for unit economics, review packet security, and package health |

</details>

<details>
<summary><b>The 11 phases and the 6 product gates</b></summary>

| Phase | Gate ID | Focus |
|---|---|---|
| 0 | `phase0_requirements` | Electrical net table, safety/regulatory scope, export controls, environmental envelope |
| 1 | `phase1_parts` | Component selection, `>= 3x` stock, EOL/NRND, derating, clone/MPN checks, 4-tier AVL |
| 2 | `phase2_schematic_sim` | Left-to-right schematic, sequencing, netlist intent assertions, `ngspice` & single-fault sim |
| 3 | `phase3_stackup_rules` | Named fab stackup (`7628`/`2116`/`3313`), copper weight, BGA/HDI, locked design rules |
| 4 | `phase4_placement_mech` | Placement, pin proximity, density, mounting-hole/lug/antenna keepouts, MLCC stress |
| 5 | `phase5_power_thermal` | Solid GND, thermal vias, islands/necks, PDN `Z_target`, trace drop, `T_J` / `R_theta` |
| 6 | `phase6_routing_physics` | 5-step routing order, Kelvin sensing, diff skew + package flight-time, `input.sha256` lock |
| 7 | `phase7_emc_esd` | 18-category / 44-rule EMC pre-screen, CISPR 32 / FCC / IEC 61000-4-x, TVS & HV creepage |
| 8 | `phase8_adversarial_review` | Fresh independent reviewer (`designer != reviewer`), adversarial critique, mutation testing |
| 9 | `phase9_fab_package` | DRC summary, Gerber/ODB++/IPC-2581/IPC-D-356A, BOM/CPL parity, DFT/NPI, SHA-256 manifest |
| 10 | `phase10_bench_bringup` | Virtual board/ELF tests *(or `NA` if bare hardware)* + safety & thermal bench bring-up |

| Gate | Focus |
|---|---|
| 1 | Market analysis, review mining, global IP/trademark, regulatory & OSS license screening |
| 2 | Customer & technician discovery (`5–10` users / `3` installers, `>= 3` price-confirmed buyers) |
| 3 | Live multi-distributor BOM/AVL pricing, volume amortization, margin & break-even model |
| 4 | Hardware design handoff to `pcb-design` (`manifest --strict`) |
| 5 | 3-layer pre-silicon firmware testing (ASan/UBSan + fuzz, Unicorn/QEMU ELF, mutation) & IoT factory provisioning |
| 6 | Source-embedded adversarial multi-model design review (`review_packet.py`) |

</details>

<details>
<summary><b>Standards and application notes behind the checklists</b></summary>

Calculated by scripts: IPC-2221 current and voltage spacing, IEC 60664-1 creepage, Arrhenius capacitor life, ST AN2867 crystal margin, CISPR 32 loop estimates. Everything else below is used in the review guides; no script certifies a board against it.

| Domain | Standards & Primary App Notes |
|---|---|
| PCB Design, Current & Fabrication | IPC-2221B/C, IPC-2152, IPC-6012F (Class 2/3), IPC-4761 (Type VII), IPC-T-50M, IPC-7351, IPC-7525, IPC-9701 |
| Assembly & Quality | IPC-A-610J, J-STD-001J (§7.5.14 & Annex C), IPC-7095E, J-STD-020, J-STD-033, AIAG-VDA FMEA (2019), SAE J1739:2021 |
| Electrical Safety & Isolation | IEC 60664-1:2007/:2020 / -3, IEC 62368-1:2023, IEC 61800-5-1, IEC 60335-1, IEC 60601-1, IEC 62133-2, UN 38.3, ISO 26262 |
| EMC, ESD & Environmental | CISPR 32 / EN 55032, FCC Part 15, IEC 61000-4-2/-4/-5/-6, IEC 60068-2-x, Henry Ott |
| Cyber, Wireless & Export Controls | EU CRA, EN 18031, Matter/Thread/BLE/BTHome, Wassenaar Arrangement, US EAR/ITAR, EU Dual-Use 2021/821 |
| Silicon & Power App Notes | ST AN2867, TI SLVA959B / SLUA271 / SLUA618 / SNLA426, ADI AN-139 / AN-1368 |

</details>

<details>
<summary><b>Other ways to install</b></summary>

**Claude Code plugin marketplace**

```bash
/plugin marketplace add bytarik/hardware-engineering-skills
/plugin install hardware-engineering-skills@hardware-engineering-skills
```

**Clone and link by hand**

```bash
git clone https://github.com/bytarik/hardware-engineering-skills.git ~/hardware-engineering-skills

# Shared Agent Skills directory
mkdir -p ~/.agents/skills
ln -sfn ~/hardware-engineering-skills/skills/pcb-design ~/.agents/skills/pcb-design
ln -sfn ~/hardware-engineering-skills/skills/hardware-product-engineering ~/.agents/skills/hardware-product-engineering

# Optional harness links (Claude Code, OpenAI Codex, Gemini/Antigravity)
for dir in ~/.claude/skills ~/.codex/skills ~/.gemini/config/skills; do
  mkdir -p "$dir"
  ln -sfn ~/.agents/skills/pcb-design "$dir/pcb-design"
  ln -sfn ~/.agents/skills/hardware-product-engineering "$dir/hardware-product-engineering"
done
```

</details>

## Tests

```bash
python3 -B skills/pcb-design/scripts/run_tests.py
python3 -B skills/hardware-product-engineering/scripts/run_tests.py
```

The suite compares results with hand-calculated values and runs on Linux, macOS, and Windows with Python 3.10 to 3.13. `run_tests.py --mutate <script>` breaks a script on purpose and counts how many broken lines the tests notice.


## Limits

This is a pre-check, not a certificate. It does not replace EMC or safety testing in a laboratory, regulatory approval, or a qualified engineer's signature for mains, high-voltage, battery, medical, automotive, or other safety-critical hardware.

Found a board it gets wrong? [Open an issue](https://github.com/bytarik/hardware-engineering-skills/issues) with the netlist or a cut-down version of it. A missed fault is the most useful thing you can send.

## License

[MIT](LICENSE)
