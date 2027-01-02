# Hardware Engineering Skills

![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
![Python: 3.10+ stdlib](https://img.shields.io/badge/python-3.10%2B%20stdlib--only-green.svg)
![Spec: Agent Skills](https://img.shields.io/badge/spec-agentskills.io-orange.svg)
[![CI](https://github.com/bytarik/hardware-engineering-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/bytarik/hardware-engineering-skills/actions/workflows/ci.yml)
[![Listed in Awesome Agent Skills](https://sagargupta.online/awesome-skills/badge.svg)](https://github.com/Sagargupta16/awesome-skills)

Deterministic, standards-grounded **Agent Skills** for end-to-end electronic hardware design, verification, manufacturing release, and commercial product engineering. Compatible with the [Agent Skills specification](https://agentskills.io) across **Claude Code**, **OpenAI Codex**, **Gemini / Antigravity**, and any compatible CLI/IDE agent harness.

Every included Python script runs on **Python 3.10+ standard library only** (zero mandatory `pip` dependencies; `PyYAML` optional for `validate_skill.py`).

## Included Skills

| Skill | Version | Scope | Scripts |
|---|---|---|---|
| **[`skills/pcb-design`](skills/pcb-design/SKILL.md)** | `1.2.0` | 11-phase (Phase 0–10) PCB/PCBA engineering: requirements & compliance, dynamic regional sourcing & canonical datasheets, component selection/AVL, schematic & SPICE/single-fault simulation, unified board-graph C1–C7 verification (*experimental*), stackup & rules, placement & mechanics, power/thermal/PDN, routing physics, EMC/ESD/HV isolation, adversarial review, field post-mortems, DFM/DFA/DFT & SHA-256 release manifests, and bench bring-up. | 18 stdlib scripts |
| **[`skills/hardware-product-engineering`](skills/hardware-product-engineering/SKILL.md)** | `1.0.0` | 6-gate commercial hardware product lifecycle: dynamic regional market & app-store review mining, 4-tier compliant research playbook, IP/regulatory/OSS license screening, customer discovery, Incoterms BOM triangulation, true net-contribution unit economics & FX shock modeling, 3-layer pre-silicon embedded firmware verification, IoT factory provisioning/signed OTA, and adversarial multi-model review. | 5 stdlib scripts |

## Installation

### Option 1: `npx skills` (Recommended)

```bash
npx skills add bytarik/hardware-engineering-skills
```

### Option 2: Claude Code Plugin Marketplace

```bash
/plugin marketplace add bytarik/hardware-engineering-skills
/plugin install hardware-engineering-skills@hardware-engineering-skills
```

### Option 3: Clone & Symlink Manually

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

## Architecture & Gate Flows

### 1. `pcb-design` — 11-Phase Deterministic Gate Flow

Risk-based routing keeps simple tasks fast (**Mode A**: `<= 2 layers, <= 30 V DC, <= 2 A`; **Mode B**: revision/release audit; **Mode C**: `>= 3 layers`, `> 30 V DC / 30 V AC`, `> 2 A continuous`, mains/isolation, Li-ion/BMS, safety functions, BGA/HDI, or commercial EVT/DVT/PVT).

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

### 2. `hardware-product-engineering` — 6-Gate Commercial Flow

| Gate | Focus |
|---|---|
| 1 | Market analysis, review mining, global IP/trademark, regulatory & OSS license screening |
| 2 | Customer & technician discovery (`5–10` users / `3` installers, `>= 3` price-confirmed buyers) |
| 3 | Live multi-distributor BOM/AVL pricing, volume amortization, margin & break-even model |
| 4 | Hardware design handoff to `pcb-design` (`manifest --strict`) |
| 5 | 3-layer pre-silicon firmware testing (ASan/UBSan + fuzz, Unicorn/QEMU ELF, mutation) & IoT factory provisioning |
| 6 | Source-embedded adversarial multi-model design review (`review_packet.py`) |

## CLI Tools Catalog

### `skills/pcb-design/scripts/`

| Script | Purpose |
|---|---|
| `gate_state.py` | 11-phase gate state machine with suffix-closed invalidation, evidence hashes, independent-reviewer enforcement, and SHA-256 release manifests |
| `pcb_calc.py` | 15 deterministic calculators: `via`, `trace`, `kelvin`, `emc`, `divider`, `crystal`, `stub`, `snubber`, `reliability`, `creepage`, `therm`, `buck`, `filter`, `skew`, `pdn` |
| `intent_check.py` | Verifies KiCad XML netlists against `must_connect` / `must_not_connect` / `must_be_open` intent assertions or flat pin maps |
| `drc_audit.py` | Summarizes KiCad DRC/ERC JSON (never trusting raw exit code 5), runs PCB-vs-Gerber line-by-line matching (`gerber-match`), and checks 1:1 `bom-cpl-match` |
| `pcb_audit.py` | Zero-`pcbnew` streaming `.kicad_pcb` auditor: `proximity`, `mounting-holes`, `density` (including inverted inner-corner arcs), `trace-drop` (Dijkstra), `board-mate`, `decoupling`, `assembly-limits`, `via-budget`, `esd-ground`, `noisy-plane`, `return-path`, and `layout-diff` (what a re-route silently changed) |
| `gerber_audit.py` | Finds unmasked vias inside soldered pads in the released Gerber X2 + Excellon package and rates them by hole/solder volume |
| `netlist_rules.py` | *Experimental* list-free schematic screening (reversed parts, swapped buses, USB-C CC, voltage limits) with printed coverage. Blind score so far: 2 of 22 faults, so it never replaces `intent_check.py` |
| `copper_solver.py` | *Experimental* DC solver for pours, tracks, and vias: voltage drop, worst via share, and local current density with a grid error band |
| `block_check.py` | Block workbook: datasheet limits, current tree, regulator/switch/bridge/filter/clamp calculations, and copper paths found from the netlist; reports whatever nobody calculated |
| `board_graph.py` (+ `bg_checks.py`, `bg_physics.py`, `bg_postlayout.py`) | *Experimental* unified C1–C7 board-graph engine: integrity & provenance, interface/back-feed/rise-time, MNA + coupled whole-board power solver, derating/component stress, dynamics + embedded `libngspice` DC/AC/`.tran` cross-checks + ST AN2867 crystals, coupled electro-thermal/runaway, and PCB copper/2D-KCL/HV-clearance back-annotation + single-fault FMEA |
| `run_checks.py` | Runs a JSON list of checks in parallel and writes one verdict plus JSON and SARIF reports |
| `assembly_prep.py` | JLCPCB `cpl-fix` (rotation/centroid offset, orientation audit CSV, inch-scale trap rejection) and `lcsc-check` (live API or `--mock-json`) |
| `datasheet_lookup.py` | Offline canonical OCM datasheet/errata/PCN URL builder & 4-region distributor/search-query generator (`urls` and `bom-plan`) |
| `validate_skill.py` | Validates Agent Skills frontmatter, symlinks, balanced Markdown links, single-level references, placeholders, Python syntax, and executable bits |
| `run_tests.py` | Regression test suite with hand-computed numerical assertions and adversarial gate-security tests |

### `skills/hardware-product-engineering/scripts/`

| Script | Purpose |
|---|---|
| `unit_economics.py` | Currency-agnostic landed cost, volume amortization, gross margin, distributor discount, net contribution (commission/shipping/RMA/cloud), FX shock, and break-even calculator |
| `bom_triangulate.py` | Multi-region BOM quote triangulator: normalizes Incoterms (`EXW`/`FOB`/`CIF`/`DDP`), excludes out-of-stock ghost listings, checks ECIA authorized channels, stock, staleness, and inflation |
| `review_packet.py` | Builds source-embedded adversarial review packets (`{file:...}` with path-traversal protection and opt-in `{cmd:...}`) and appends audit logs |
| `validate_skill.py` | Self-contained skill package validator |
| `run_tests.py` | Regression test suite for unit economics, review packet security, and package health |

## Global 4-Region Sourcing & Research Playbook

Both skills avoid single-site lock-in across **North America**, **Europe**, **Asia (China / Japan / Taiwan / Korea)**, and **Turkey / MENA**:
- **4-tier compliant search ladder:** official structured APIs (Nexar/Octopart, TrustedParts/ECIA, DigiKey/Mouser/Farnell/TME/LCSC, Apple RSS, Discourse JSON, FCC/EUR-Lex/WIPO) -> cross-distributor & price aggregators -> canonical OCM URLs & cross-language search operators -> user-assisted handoff on CAPTCHA/`403` (never bypass anti-bot walls).
- **Dynamic user-location/market adaptation & never-settle phase checkpoints:** pre-listed regions are an extensible baseline, never a closed catalog. Both skills ask for missing country/market/currency context, discover live local suppliers, EMS houses, review platforms, and national regulations dynamically, and confirm with the user whether research depth is sufficient before advancing across Mode B/C gates.
- **Field-proven post-mortems:** dedicated anonymized `Mistake -> Root Cause -> Fix -> Automated Guard` catalogs covering high-voltage/PTC/lug mechanics, bootloader & leakage traps, firmware/test blindness, commercial margin illusions, and IoT proxy/MQTT/OTA hardening.

## Quick Examples

```bash
# Canonical datasheet, errata & 4-region sourcing plan (offline, zero network)
python3 -B skills/pcb-design/scripts/datasheet_lookup.py urls STM32G473VET6 --country "Brazil" --extra-site "localdist=https://example.com/search?q={mpn}"
python3 -B skills/pcb-design/scripts/datasheet_lookup.py bom-plan release/bom.csv --top 25 --country "Germany" --out design/lookup-plan.md

# Multi-region BOM quote triangulation (Incoterms, ECIA channel, staleness, ghost & inflation)
python3 -B skills/hardware-product-engineering/scripts/bom_triangulate.py quotes.csv --build-qty 100 --require-multi-region

# PCB physics & safety pre-screen
python3 -B skills/pcb-design/scripts/pcb_calc.py creepage --v-rms 250 --u-imp-kv 2.5 --pd 2 --cti-group IIIa --insulation reinforced --altitude-m 4000 --slot-mm 1.0
python3 -B skills/pcb-design/scripts/pcb_calc.py crystal --cl-pf 12 --cstray-pf 3 --esr-ohm 60 --gm-ma-v 10 --freq-mhz 16 --c0-pf 3

# DRC & fabrication package checks
python3 -B skills/pcb-design/scripts/drc_audit.py drc design/gates/drc.json
python3 -B skills/pcb-design/scripts/drc_audit.py gerber-match board.kicad_pcb release/gerbers.zip
python3 -B skills/pcb-design/scripts/drc_audit.py bom-cpl-match release/bom.csv release/cpl.csv

# Unified board-graph C1-C7 verification (experimental)
python3 -B skills/pcb-design/scripts/board_graph.py draft design/net.xml --out design/board_graph.json
python3 -B skills/pcb-design/scripts/board_graph.py check design/board_graph.json design/net.xml --board board.kicad_pcb

# Currency-agnostic hardware unit economics
python3 -B skills/hardware-product-engineering/scripts/unit_economics.py \
  --bom-usd 10.71 --pcb-usd 1.80 --pcba-usd 2.50 --enclosure-usd 3.00 \
  --customs-pct 10 --shipping-usd 1.86 --currency USD --fx-rate 1.0 \
  --sale-price 49.00 --vat-pct 20 --dealer-pct 25 --fixed-cost 5000 --qty 5,20,100,500
```

## International Standards Referenced

| Domain | Standards & Primary App Notes |
|---|---|
| PCB Design, Current & Fabrication | IPC-2221B/C, IPC-2152, IPC-6012F (Class 2/3), IPC-4761 (Type VII), IPC-T-50M, IPC-7351, IPC-7525, IPC-9701 |
| Assembly & Quality | IPC-A-610J, J-STD-001J (§7.5.14 & Annex C), IPC-7095E, J-STD-020, J-STD-033, AIAG-VDA FMEA (2019), SAE J1739:2021 |
| Electrical Safety & Isolation | IEC 60664-1:2007/:2020 / -3, IEC 62368-1:2023, IEC 61800-5-1, IEC 60335-1, IEC 60601-1, IEC 62133-2, UN 38.3, ISO 26262 |
| EMC, ESD & Environmental | CISPR 32 / EN 55032, FCC Part 15, IEC 61000-4-2/-4/-5/-6, IEC 60068-2-x, Henry Ott |
| Cyber, Wireless & Export Controls | EU CRA, EN 18031, Matter/Thread/BLE/BTHome, Wassenaar Arrangement, US EAR/ITAR, EU Dual-Use 2021/821 |
| Silicon & Power App Notes | ST AN2867, TI SLVA959B / SLUA271 / SLUA618 / SNLA426, ADI AN-139 / AN-1368 |

## Verification & CI

Run both validators and regression suites locally:

```bash
python3 -B skills/pcb-design/scripts/validate_skill.py skills/pcb-design
python3 -B skills/pcb-design/scripts/run_tests.py
python3 -B skills/hardware-product-engineering/scripts/validate_skill.py skills/hardware-product-engineering
python3 -B skills/hardware-product-engineering/scripts/run_tests.py
```

GitHub Actions (`.github/workflows/ci.yml`) executes all checks on `ubuntu-latest`, `macos-latest`, and `windows-latest` across Python 3.10, 3.11, 3.12, and 3.13.

## Safety Disclaimer

These skills and analytical calculators provide engineering pre-screening and process discipline. They do **not** replace accredited EMC/safety laboratory testing, formal regulatory certification, or sign-off by a qualified engineer for mains-connected, high-voltage, medical, automotive, battery/BMS, or safety-critical hardware.

## License

[MIT](LICENSE)
