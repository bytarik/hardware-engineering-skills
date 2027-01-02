# 05 — EDA Pitfalls, Bundled Tooling & Invalidation Matrix

## Table of Contents
- [1. KiCad, MCP, Autorouter & Tool-Blindness Pitfalls](#1-kicad-mcp-autorouter--tool-blindness-pitfalls)
- [2. Bundled Scripts & Open-Source Ecosystem](#2-bundled-scripts--open-source-ecosystem)
- [3. Cross-EDA Platform Mapping (KiCad / EasyEDA Pro / Altium)](#3-cross-eda-platform-mapping-kicad--easyeda-pro--altium)
- [4. Change & Invalidation Matrix](#4-change--invalidation-matrix)

---

## 1. KiCad, MCP, Autorouter & Tool-Blindness Pitfalls

Lessons distilled from real production repositories and automated EDA runs:

- **KiCad GUI lock (`*.lck`):** the rule is in `SKILL.md`. Two orders work: GUI closed, edit on disk, reopen; or GUI open, edit by IPC/MCP, save from the GUI.
- **MCP `batch_add_and_connect`:** Multi-unit symbols (e.g., 74AHCT125) may be placed as Unit A repeatedly (triggering 100+ ERC errors). Test multi-unit symbols on a scratch sheet first and separate `batch_add_components` from `batch_connect`.
- **MCP `delete_trace` and `run_erc`:** `delete_trace` may delete the nearest wrong trace; delete by exact endpoints in file automation. `run_erc` wrappers may truncate at the first 30 violations — always run `kicad-cli` directly for official reports.
- **`kicad-cli pcb drc`:** May cap reporting at **199** entries per violation type; add `--all-track-errors` and read **warnings**, not just errors.
- **`pcbnew` `pad.GetLayer()` bug:** Can return `F.Cu` even for pads flipped onto `B.Cu` (hiding real bottlenecks!). Always use **`pad.IsOnLayer(layer)`**.
- **`pcbnew` `ZONE()` and `FootprintLoad`:** Default `ZONE()` clearance (0.5 mm) can fragment pours. `FootprintLoad` can hang on `kimathLogOverflow` dialogs in some libraries; parse `.kicad_mod` as plain text in automation.
- **Library polarity mismatches:** Verify KiCad `BAV99` (pin 1 labeled `"K"` vs. vendor anode) and `XT60`/`XT30` (pad 1 may be `"−"`).
- **Freerouting / autorouters:** Some autorouters ignore copper zones and plow foreign traces through power pours. Tools that write their minimum achieved clearance back into project rules can grade their own homework — keep approved rule files locked separately.
- **"Floating copper" counts:** Testing whether a via *center* lies inside a pour island reports false islands, because many islands touch a via or through-hole pad only at its edge (one audit listed 27 islands; all 27 were connected). Test shape contact, and let the EDA tool's own connectivity decide before stitching or deleting copper.
- **Checkers see different faults:** On a small set of seeded faults, a copper solver caught thinned power paths and lost current vias that schematic-aware tools missed, while those tools caught swapped I2C lines and missing capacitors. Run both kinds; neither result proves the other unnecessary.
- **Tool-blindness ("read-the-wrong-thing") examples:**
  - Cached 3D models showing nonexistent 8.477 mm TH leads on an SMD-converted footprint while the drill file had zero holes.
  - Bounding-box calculators reporting 20 discrete gold square pads (**21.93 mm²**) as 61.0 mm².
  - Gerber checkers lacking `obround` aperture handling reporting false short circuits.
- **KiCad 11 IPC API transition:** *(Version-dependent roadmap note; verify against your installed release notes.)* Ecosystem MCP servers are transitioning away from SWIG `pcbnew` toward the official **IPC API + `kicad-cli`** stack. Prefer IPC API + `kicad-cli` for new automation.
- **MCP audit caveats:** *(Verify against your installed version.)* Some MCP decoupling audits check connectivity only (`pcb_distance_checked: false`), returning `INCOMPLETE` when distance proof is missing; some release-evidence helpers treat missing fields as zero — always verify schematic-to-PCB parity independently.

- **List-free rules are screening, not a gate:** `scripts/netlist_rules.py` sees names and topology (reversed parts, swapped buses, odd-one-out channels); it cannot see wrong *values* such as a 10× smaller inductor, an undersized fuse, or a bad RC. Those need `intent.json`, `pcb_calc.py`, the datasheet, and an independent reviewer reading the raw netlist.
- **Try a checker on boards it has never seen.** On some forty public boards the first run of these scripts called many good circuits wrong and passed over whole chips, although all tests were green. What helped was running them on finished products, where nearly every violation is a mistake of the checker, and putting faults into the same files, so that fewer false alarms did not come from looking away.
- **Part-name lists go stale:** an ESD, package, or bus-name regex silently misses the next vendor's part. Prefer pin types and topology; print what was *not* recognized.

### 1B. Where faults survive, and what catches them

Each row cost somebody a board or a wrong review. The right column is the method, not a reminder to be careful.

| Where it hides | Why everyone misses it | What catches it |
|---|---|---|
| **A design rule that is off or was lowered.** One public board shipped with copper 0.105 mm from a USB locating hole. Its copper-to-hole rule was 0, so DRC was silent, and in one batch the hole was plated and shorted 3.3 V to ground. | A clean DRC is read as "no fault", not as "no fault among the rules that are on" | `run_checks.py <folder>` runs DRC and ERC again on a copy where such rules (shorts, holes, edges, open pins) are back on. Exceptions in `.kicad_dru` are only listed: read their conditions |
| **Symbol pin order against the package** (`GDS` / `GSD`) | ERC and DRC agree with each other, both trust the symbol | `package-pinout` in `netlist_rules.py`; the pin ledger for everything else |
| **A TVS that protects nothing:** its clamping voltage lies above the limit of the part behind it | The stand-off voltage looks right | clamp block in the board graph, with every protected part listed |
| **Datasheet numbers from memory** | They are nearly right, and they look calculated | facts with page and quote in `ledger.py`; the quote must be in the text, the number in the quote |
| **A second board, an old copy, or an unused sheet** in the folder | The first file that opens is taken for the project | `project_scan.py` |
| **Parts list, netlist, or Gerber of another day** | File dates change with every copy | comparison by content: `project_scan.py`, `drc_audit.py gerber-match` |
| **A side effect of a revision** | The review looks at what was meant to change | `ledger.py diff` with a plan: pins that moved without one |
| **The unread remainder** ("the other pins are standard") | Nobody writes down what was not looked at | pins stay open in the ledger, parts stay uncalculated in the graph, `NOT CHECKED` lines |
| **Text on the drawing that contradicts the data** (copper 70 um in the note, 35 um in the stackup) | The fabricator reads the note, the tool reads the file | `copper-note` in the scan; read every note |
| **Two correct pins that are wrong together.** `DE` and `RE` of an RS-485 chip joined to one controller pin: each has an internal 2 MOhm pull, one down and one up. Every quote was right, and the level during reset was still undefined | A pin is checked against its own row in the table | `reset-level` in `netlist_rules.py`; in the ledger, read the other pins under `beside` too |
| **A pin that the boot ROM drives.** Many controllers run a boot program after reset that switches pins to outputs, also when you never use it. On an STM32 `PA6` can go to 3.3 V that way (AN2606); on one board it was the enable of an output | The reset table says "floating input", and the schematic looks right | `boot-pins` in `netlist_rules.py` lists every controller pin that leads to an enable, a gate, or a driver input. It cannot know what the ROM does: read the boot chapter for each of them, and quote it in the ledger with `source`. Against an internal pull-up of about 40k, a 2.2k to ground wins and 100k does not. Against a pin that the ROM drives as an output no resistor wins: use another pin. The ROM also listens: noise or traffic on a UART, CAN, or USB input it watches can hold it in the boot program, so look at what is connected there as well. An empty chip may enter the ROM by itself at its first power-up |
| **A quote from the neighbouring row.** The words are in the datasheet and the number is in the quote, but the row belongs to another package, supply, or test condition | The text search finds it, so the ledger is green | read the table head and the condition column with the row, and put the condition into the quote |
| **A calculation that was right once.** Threshold of a digital input, range of a current loop, ripple at a feedback pin: done by hand, written into a text file, and never again. In a blind trial this was the main cause of missed faults | The note says "calculated", and nobody reads it again when `R30` changes | `formulas` in the board graph: every run repeats them with the values of the netlist and all tolerances |
| **A plan that names the part and not the result.** `R48 added` fits 10k to ground, 10R, and 10k to 3.3 V | The change is ticked off because it happened | `expect` in the change plan: value of the part and net of each pin |
| **A tolerance somebody typed in** (`five_v_tolerant`) | The calculation believes it, so everything is green | the graph lists it as an assumption; the ledger compares it with the quoted pin table |
| **Equal parts that are wired unequally** | The first channel is checked, the others are "the same" | `same_as` in the ledger, `check_channels` in `netlist_rules.py` |
| **Voltages that move together** (gate and source, cell taps) | Highest minus lowest gives absurd numbers, so the check is ignored | `rides` in the board graph |
| **Names that a tool writes for itself.** KiCad 10 puts the pad number behind every pin name (`VCP_12`), in the netlist and in the board. Every rule that looks for `VCP` goes quiet, and quiet looks like clean | The output still says "0 violations" | the scripts take the number off again; for your own scripts, count how many pins a rule looked at |
| **A part that is not called what it is:** `IC2`, `GL850G1`, `FET1`, `LAN_CON1`. Imported and older projects do it all the time | A rule for `U*` skips the main chip and nobody is told | `part_kind` reads package, value, and pins; the ledger lists every part |
| **Symbols whose pins are all "passive"** (many maker libraries) | ERC passes, because it has nothing to compare | `pin-types` in `netlist_rules.py` names them: read their pins one by one |
| **A check that skips what it does not understand.** A shunt with four connections had its current and rating entered, and no line said that nobody used them | Entered data looks like checked data | after entering a limit, look for the line that uses it, or put a wrong value in once and see it fail |
| **Two poles and two data lines.** An electrolytic capacitor drawn upside down, MISO and MOSI exchanged: both are complete connections | ERC and DRC see joined pins of type passive or bidirectional | `cap-reversed` and `spi-crossed` in `netlist_rules.py`; silent when neither net nor pin has a telling name |
| **A label on two sheets.** `NMI` on the root sheet and `NMI` inside `/Power/` are two nets. On one public board the interrupt of the power chip never reaches the processor | Both ends are drawn and have the same name | `single-pin` in `netlist_rules.py` shows the twin; use a hierarchical or global label |
| **A package from another family.** `BC547` is C-B-E in TO-92. On an SOT-23 footprint the same symbol needs a part that nobody sells under that name | Schematic, footprint, and DRC agree with each other | `package-pinout` in `netlist_rules.py` |
| **Copper areas older than the layout.** The file keeps the last fill; DRC from the command line may use it as it is | 3.3 V "touches" ground, or worse, the export carries the old fill | `zone-fill` in `drc_audit.py`; fill again (key B), save, repeat. `kicad-cli` 10 has `--refill-zones` |
| **Net names that differ and connections that do not** (older KiCad, imported board) | Hundreds of parity lines hide the one that matters | `pcb_audit.py parity` compares what is joined, not what it is called |
| **The current limit at its guaranteed end, not its typical one** | The curve in the datasheet shows typical | `i_max_from_r` with the datasheet minimum |

**Reading traps in KiCad files and datasheets**

- `300µ` on a shunt is 300 uOhm, `R001` is 1 mOhm, `2R2` is 2.2 Ohm. A reader that drops the unit is wrong by a factor of a million.
- Ratings often sit in a symbol field ("Remarks: min. 100V"), not in the value.
- Power resistors have three pads and two nets; four-terminal shunts have two current pins and two sense pins.
- A net name is no proof of a connection, and a changed name no proof of a change: compare which pins are joined.
- `dnp` may be set on the symbol, on the sheet, or only on the board. KiCad 6 keeps part numbers of all sheets in the root file, later versions in each sheet.
- A reused sheet is one file and several circuits: count uses, not files.
- A PDF that a tool cannot read returns an empty or garbled text, not an error. Look for a number you can see before trusting a search.
- Assigning a pad's whole current to each layer, or to one via, invents hot spots. IPC-2221 treats a via as a long wire; between two pours the copper at both ends cools it. Count the vias beside it too: nine hot vias in one 20 mm pour share the same cooling, and the one in the middle gets far hotter than a single via would.

### 1C. A new board from nothing, with scripts

An agent without a graphical editor can write a complete KiCad project. One file holds parts, nets, and places; small scripts turn it into schematic and board, so every change is repeatable. This order worked on a 143-part, four-layer board:

1. **Parts first.** Get the datasheet of every chip and its text (`ledger.py text part.pdf --out design/datasheets/PART.txt`). Fix pin numbers, exposed pad, support parts, and fault pins from the table, not from memory.
2. **Schematic.** Write one sheet per function with real library symbols and footprints, export the netlist, and compare it pin by pin with your source file. Draw wires inside a block where you can: a sheet that joins everything by labels is correct and hard to review.
3. **Check before placing:** `run_checks.py <folder>`, then ledger, board graph, and `intent.json`. Changes are cheap here. Move them into the change plan once the baseline is frozen, and do not overwrite the baseline to make a check quiet.
4. **Lock the rules** (stackup, classes, `.kicad_dru`) before the first track. If one footprint breaks a rule, write an exception for that footprint; never lower the rule for the board.
5. **Place** connectors, then power loops, then the controller, then the rest. Render the edges and look: no rule notices a terminal block that opens towards the inside.
6. **Route.** Without a router installed, a two-layer grid router with rip-up and a price of 3 to 5 mm per via is enough for slow signals once power, switching loops, clocks, and differential pairs are laid by hand; keep vias out of SMD pads. Never install a tool without asking.
7. **Fill and check.** `pcbnew` 9.0.0 crashes when zones are filled on a board that was only built in memory: save it, load it in a new process, fill, save. Keep a copy of `.kicad_pro`, saving the board may rewrite it.
8. **Audit the copper** with the board graph on the routed board, `esd-ground`, `open-vias`, and `gerber-match`. DRC was at 0 while surge clamps hung on a single via.
9. **Regenerating the ledger by script defeats it.** Only the entries whose surroundings did not change may be carried over; close the others one by one with `ledger.py accept`.
10. **Revise, do not rebuild.** Running all scripts again moves most tracks, and the old review is worth nothing. Load the accepted board, keep its copper as fixed obstacles, remove only the tracks of the planned nets, and route those. `pcb_audit.py layout-diff` against `design/baseline.kicad_pcb` must then name the planned nets and parts and no others; with `--plan` (and always in `run_checks.py`) it fails if it does.

### 1D. Hardware-as-Code Principles
- **Single source of truth & determinism:** Generate schematic, intent assertions, BOM, and placement from one authoritative definition; sort pad lists deterministically before passing them to routers so schematic reordering never perturbs routing.
- **Single-command parallel verification:** Run independent checks concurrently (`& ... wait`) targeting 15–60 s turnaround; optimize slow tools with caching or compiled helpers instead of reducing test coverage.
- **Multi-board families:** Drive core + daughterboard variants from one script suite via an environment selector (e.g., `BOARD=daughter`).
- **Offline PDF reading:** When `pdftotext`/`pdftoppm` are unavailable on macOS, fall back to system PDF APIs/QuickLook (`qlmanage -t`, `sips`); if a distributor PDF returns blank or non-English pages, fetch the primary manufacturer English datasheet.

---

## 2. Bundled Scripts & Open-Source Ecosystem

- **Self-contained portable scripts bundled in `scripts/` (Python 3.10+ stdlib only, zero mandatory third-party deps):**
  - `scripts/project_scan.py` — Inventory of a project folder: boards, sheet tree, parity, switched-off rules, stale exports, reading list.
  - `scripts/ledger.py` — Pin ledger with datasheet quotes, and netlist differences against a change plan.
  - `scripts/gate_state.py` — 11-phase gate state machine, evidence integrity, and SHA-256 release manifests.
  - `scripts/pcb_calc.py` — 15 deterministic physics, EMC, safety, PDN, SI, and lifetime calculators.
  - `scripts/intent_check.py` — Schematic intent assertions vs. KiCad XML netlist (structured list or flat pin map).
  - `scripts/drc_audit.py` — KiCad DRC/ERC critical-warning summarizer, `gerber-match`, and 1:1 `bom-cpl-match`.
  - `scripts/pcb_audit.py` — Zero-`pcbnew` streaming `.kicad_pcb` auditor: `proximity`, `decoupling`, `mounting-holes`, `density`, `trace-drop`, `board-mate`, `assembly-limits`, `via-budget`, `esd-ground`, `noisy-plane`, `return-path`, and `layout-diff`.
  - `scripts/gerber_audit.py` — Released Gerber X2 + Excellon audit: unmasked vias in soldered pads with hole/solder volume ratio.
  - `scripts/netlist_rules.py` — *Experimental* list-free schematic screening with printed coverage.
  - `scripts/copper_solver.py` — *Experimental* DC solution of pours, tracks, and vias: drop, worst via share, local current density, grid error band.
  - `scripts/run_checks.py` — Checks a whole project folder without a config, or runs a JSON list of checks; one verdict, JSON, and SARIF (`assets/checks-schema.md`).
  - `scripts/assembly_prep.py` — JLCPCB `cpl-fix` (top/bottom rotation & centroid offset, inch trap guard, orientation audit CSV) and `lcsc-check` (unofficial web-catalog JSON endpoint or `--mock-json`).
  - `scripts/datasheet_lookup.py` — Offline canonical OCM datasheet/errata/PCN URL builder & extensible regional search-query generator (`urls` and `bom-plan` with `--country` / `--extra-site`).
  - `scripts/validate_skill.py` — Agent Skills package integrity, symlink, link-parser, and Python syntax validator.
  - `scripts/run_tests.py` — Full regression suite with hand-computed assertions; run after every skill edit.
- **Complementary open-source tools (verify version, commit, and license before installing):**
  1. `github.com/aklofas/kicad-happy` (`analyze_emc.py`): analytical EMC pre-check with 44 rules in 18 groups.
  2. `github.com/daishuge/pcb-skill`: Netlist intent assertion workflow + raw Gerber/drill inspection.
  3. `github.com/Keitark/pcba-design-skills`: Gate state-machine & hash-locked manifest concepts.
  4. `github.com/John-owo/pcb-agent-workflow` (`pixel_compare.py`): Pixel-level EQ / fab-file diffing.
  5. `github.com/TommyHolt/trouting` & `Konnect-EDA`: Pour-aware PathFinder routing and IPC-API Rust MCP server.
- **Optional deeper local automation:** Projects needing FEM thermal maps, 2D DC current-density solvers, plate-modal vibration checks, or SPICE single-fault sweeps can plug them into `design/gates/phase-NN.md` as extra evidence alongside the bundled portable scripts.

---

## 3. Cross-EDA Platform Mapping (KiCad / EasyEDA Pro / Altium)

`scripts/gate_state.py` and `scripts/pcb_calc.py` are **100% EDA-agnostic**. Map CAD-specific steps as follows:

| Capability | KiCad 9 / 10 | EasyEDA Pro | Altium Designer |
|---|---|---|---|
| Design rules | `.kicad_dru` (`memberOfFootprint`) | Design Rule Manager | Design Rules (Query) |
| DRC & schematic parity | `kicad-cli pcb drc --schematic-parity --all-track-errors --exit-code-violations` | Update PCB + Design Rule Check | Project Validate + DRC |
| Fab outputs (Gerber/ODB++/IPC-2581/BOM/CPL) | `kicad-cli` / KiBot (`pos --units mm --exclude-dnp`) | Export → Fabrication / BOM / Pick&Place (mm) | OutJob (ODB++/IPC-2581/Pick&Place/BOM) |
| Netlist assertions (`design/intent.json`) | KiCad XML netlist | EasyEDA Pro netlist export | IPC-D-356A / EDIF / Protel netlist |

---

## 4. Change & Invalidation Matrix

`scripts/gate_state.py invalidate --change <type>` enforces a **suffix-closed** invalidation policy — no downstream gate may remain `PASS` while an upstream gate is `BLOCKED`:

| `--change` Type | Gates Marked `BLOCKED` | Rationale |
|---|---|---|
| `requirements` | `phase0_requirements`..`phase10_bench_bringup` (all) | Changing the design envelope invalidates every downstream gate. |
| `part` | `phase1_parts`..`phase10_bench_bringup` | MPN/footprint/pinout changes propagate from schematic to ordering. |
| `netlist` | `phase2_schematic_sim`..`phase10_bench_bringup` | Circuit/connectivity changes invalidate placement, routing, and fab. |
| `stackup` | `phase3_stackup_rules`..`phase10_bench_bringup` | Alters impedance, copper weight, thermal spreading, and EMC. |
| `placement` | `phase4_placement_mech`..`phase10_bench_bringup` | Requires re-checking proximity, mechanics, thermals, and routing. |
| `power_thermal` | `phase5_power_thermal`..`phase10_bench_bringup` | Copper/via/thermal changes affect routing and EMC. |
| `routing` | `phase6_routing_physics`..`phase10_bench_bringup` | Trace changes impact EMC, adversarial review, and fab outputs. |
| `bom` | `phase9_fab_package`, `phase10_bench_bringup` | Export/DNP formatting only; use `--change part` if an MPN changed. |
| `cpl` | `phase9_fab_package`, `phase10_bench_bringup` | Pick-and-place edits require regenerating the manifest hash. |
| `browser_placement` | `phase9_fab_package`, `phase10_bench_bringup` | Manual fab-portal edits block ordering until synced back via `--cpl-synced`. |
| `stock_price` | `phase9_fab_package`, `phase10_bench_bringup` | Supplier/pricing refresh only; use `--change part` if an MPN changed. |

**Rule:** No subsequent gate can receive `PASS` or `NA` while any predecessor is `BLOCKED`; updating an existing gate's status or evidence hash via `record` automatically marks all downstream satisfied gates `BLOCKED`. `--force` requires `--force-reason` and is permanently audited in `history`.
