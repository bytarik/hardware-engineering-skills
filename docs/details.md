# Details

Everything that would make the [README](../README.md) too long. Paths are relative to the repository.

- [Run the scripts yourself](#run-the-scripts-yourself)
- [Scripts of pcb-design](#scripts-of-pcb-design)
- [Scripts of hardware-product-engineering](#scripts-of-hardware-product-engineering)
- [Phases and gates](#phases-and-gates)
- [The second DRC](#the-second-drc)
- [Standards behind the checklists](#standards-behind-the-checklists)
- [Other ways to install](#other-ways-to-install)
- [Tests](#tests)

## Run the scripts yourself

Every script works without an agent. `netlist_rules.py` needs nothing but the netlist. For `board_graph.py`, `draft` writes a file with empty limits; you fill them in from the datasheets, and `check` calculates. A single block is `--block NAME`.

| Exit code | Meaning |
|---|---|
| `0` | Nothing wrong was found in what was checked |
| `1` | At least one violation |
| `2` | Something is missing or could not be checked |

`--strict` also returns `2` for open `REVIEW` lines and for assumptions nobody accepted.

```bash
S=skills/pcb-design/scripts
kicad-cli sch export netlist --format kicadxml -o netlist.xml board.kicad_sch

python3 $S/run_checks.py path/to/project                                   # everything that needs no input, and what was not checked
python3 $S/project_scan.py path/to/project --md intake.md                # every board, sheet, and rule; what does not fit together
python3 $S/ledger.py draft netlist.xml --out ledger.json                 # every pin to read, with reason and datasheet quote
python3 $S/ledger.py diff old.xml new.xml                                # what a revision really changed
python3 $S/netlist_rules.py netlist.xml                                   # wiring mistakes, no other input
python3 $S/board_graph.py draft netlist.xml --out board-graph.json        # finds regulators, fuses, loads; you fill in the limits
python3 $S/board_graph.py check board-graph.json netlist.xml --board board.kicad_pcb

python3 $S/pcb_calc.py via --drill 0.3 --plating-um 18 --dt 40 --current 26
python3 $S/drc_audit.py gerber-match board.kicad_pcb gerbers.zip
```


All commands with examples: [09-commands.md](../skills/pcb-design/references/09-commands.md). What the board graph holds: [board-graph-schema.md](../skills/pcb-design/assets/board-graph-schema.md).

## Scripts of pcb-design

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
| `board_graph.py` (+ `bg_buckboost.py`, `bg_checks.py`, `bg_design.py`, `bg_physics.py`, `bg_postlayout.py`) | Solves the whole board from netlist, datasheet limits, and layout: rail voltages and currents, part stress, pin levels and back-feed, ripple, temperature, copper, voltage spacing, and single faults. Repeats your own hand calculations, stored as formulas, whenever a part changes. Cross-checked with `ngspice`. [What goes in](../skills/pcb-design/assets/board-graph-schema.md) |
| `run_checks.py` | Checks a project folder without a config, strict DRC included: one board or several, finished or half drawn (it says what stage it is in and what comes next), KiCad 5 to 10. Or runs a JSON list of checks; one verdict plus JSON and SARIF reports |
| `assembly_prep.py` | JLCPCB `cpl-fix` (rotation/centroid offset, orientation audit CSV, inch-scale trap rejection) and `lcsc-check` (live API or `--mock-json`) |
| `datasheet_lookup.py` | Offline canonical OCM datasheet/errata/PCN URL builder & 4-region distributor/search-query generator (`urls` and `bom-plan`) |
| `validate_skill.py` | Validates Agent Skills frontmatter, symlinks, balanced Markdown links, single-level references, placeholders, Python syntax, and executable bits |
| `run_tests.py` | Regression test suite with hand-computed numerical assertions and adversarial gate-security tests |

## Scripts of hardware-product-engineering

| Script | Purpose |
|---|---|
| `unit_economics.py` | Currency-agnostic landed cost, volume amortization, gross margin, distributor discount, net contribution (commission/shipping/RMA/cloud), FX shock, and break-even calculator |
| `bom_triangulate.py` | Multi-region BOM quote triangulator: normalizes Incoterms (`EXW`/`FOB`/`CIF`/`DDP`), excludes out-of-stock ghost listings, checks ECIA authorized channels, stock, staleness, and inflation |
| `review_packet.py` | Builds source-embedded adversarial review packets (`{file:...}` with path-traversal protection and opt-in `{cmd:...}`), refuses names, keys, and tokens that look like credentials, and appends audit logs |
| `validate_skill.py` | Self-contained skill package validator |
| `run_tests.py` | Regression test suite for unit economics, review packet security, and package health |

## Phases and gates

`pcb-design` uses these 11 phases only for a critical board. A simple question needs one script and no phase.

| Phase | Gate ID | Focus |
|---|---|---|
| 0 | `phase0_requirements` | Electrical net table, safety/regulatory scope, export controls, environmental envelope |
| 1 | `phase1_parts` | Component selection, `>= 3x` stock, EOL/NRND, derating, clone/MPN checks, 4-tier AVL |
| 2 | `phase2_schematic_sim` | Left-to-right schematic, sequencing, netlist intent assertions, `ngspice` & single-fault sim |
| 3 | `phase3_stackup_rules` | Named fab stackup (`7628`/`2116`/`3313`), copper weight, BGA/HDI, locked design rules |
| 4 | `phase4_placement_mech` | Placement, pin proximity, density, mounting-hole/lug/antenna keepouts, MLCC stress |
| 5 | `phase5_power_thermal` | Solid GND, thermal vias, islands/necks, PDN `Z_target`, trace drop, `T_J` / `R_theta` |
| 6 | `phase6_routing_physics` | 5-step routing order, Kelvin sensing, diff skew + package flight-time, `input.sha256` lock |
| 7 | `phase7_emc_esd` | EMC checklist in 18 groups, partly by script, CISPR 32 / FCC / IEC 61000-4-x, TVS & HV creepage |
| 8 | `phase8_adversarial_review` | Fresh independent reviewer (`designer != reviewer`), adversarial critique, mutation testing |
| 9 | `phase9_fab_package` | DRC summary, Gerber/ODB++/IPC-2581/IPC-D-356A, BOM/CPL parity, DFT/NPI, SHA-256 manifest |
| 10 | `phase10_bench_bringup` | Virtual board/ELF tests *(or `NA` if bare hardware)* + safety & thermal bench bring-up |

`hardware-product-engineering` takes a product through six gates:

| Gate | Focus |
|---|---|
| 1 | Market analysis, review mining, global IP/trademark, regulatory & OSS license screening |
| 2 | Customer & technician discovery (`5–10` users / `3` installers, `>= 3` price-confirmed buyers) |
| 3 | Live multi-distributor BOM/AVL pricing, volume amortization, margin & break-even model |
| 4 | Hardware design handoff to `pcb-design` (`manifest --strict`) |
| 5 | 3-layer pre-silicon firmware testing (ASan/UBSan + fuzz, Unicorn/QEMU ELF, mutation) & IoT factory provisioning |
| 6 | Source-embedded adversarial multi-model design review (`review_packet.py`) |

## The second DRC

`run_checks.py` looks at the design rules of the project first. If rules against shorts, bad holes, or open pins were switched off, lowered, or hidden, it runs ERC and DRC once more on a copy with those rules back on.

This was added after reading about a real failure. Version 0.4.0 of a public 100 A battery board ([LibreSolar BMS C1](https://github.com/LibreSolar/bms-c1)) had copper 0.1 mm from a locating hole, and DRC said nothing because its copper-to-hole rule was 0. In one user's batch [that hole was plated and shorted 3.3 V to ground](https://github.com/LibreSolar/bms-c1/issues/55):

```text
REVIEW  [weak-rule] copper to hole (min_hole_clearance) is 0, so DRC does not test it
[ERROR] hole_clearance (151.53, 107.89): hole clearance 0.2000 mm; actual 0.1050 mm
```

## Standards behind the checklists

Calculated by scripts: IPC-2221 current and voltage spacing, IEC 60664-1 creepage, Arrhenius capacitor life, ST AN2867 crystal margin, CISPR 32 loop estimates. Everything else below is used in the review guides; no script certifies a board against it.

| Domain | Standards & Primary App Notes |
|---|---|
| PCB Design, Current & Fabrication | IPC-2221B/C, IPC-2152, IPC-6012F (Class 2/3), IPC-4761 (Type VII), IPC-T-50M, IPC-7351, IPC-7525, IPC-9701 |
| Assembly & Quality | IPC-A-610J, J-STD-001J (§7.5.14 & Annex C), IPC-7095E, J-STD-020, J-STD-033, AIAG-VDA FMEA (2019), SAE J1739:2021 |
| Electrical Safety & Isolation | IEC 60664-1:2007/:2020 / -3, IEC 62368-1:2023, IEC 61800-5-1, IEC 60335-1, IEC 60601-1, IEC 62133-2, UN 38.3, ISO 26262 |
| EMC, ESD & Environmental | CISPR 32 / EN 55032, FCC Part 15, IEC 61000-4-2/-4/-5/-6, IEC 60068-2-x, Henry Ott |
| Cyber, Wireless & Export Controls | EU CRA, EN 18031, Matter/Thread/BLE/BTHome, Wassenaar Arrangement, US EAR/ITAR, EU Dual-Use 2021/821 |
| Silicon & Power App Notes | ST AN2867, TI SLVA959B / SLUA271 / SLUA618 / SNLA426, ADI AN-139 / AN-1368 |

## Other ways to install

As a plugin in Claude Code:

```text
/plugin marketplace add bytarik/hardware-engineering-skills
/plugin install hardware-engineering-skills@hardware-engineering-skills
```

By hand, with links, so that `git pull` updates it:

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

## Tests

```bash
python3 -B skills/pcb-design/scripts/run_tests.py
python3 -B skills/hardware-product-engineering/scripts/run_tests.py
```

The suite compares results with hand-calculated values and runs on Linux, macOS, and Windows with Python 3.10 to 3.13. `run_tests.py --mutate <script>` breaks a script on purpose and counts how many broken lines the tests notice.
