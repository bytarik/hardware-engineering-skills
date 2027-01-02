# 02 — Phases 0–2: Architecture, Parts, Schematic & Simulation

## Table of Contents
- [1. Phase 0 — Requirements, Safety & Export Control Gate](#1-phase-0--requirements-safety--export-control-gate)
- [2. Phase 1 — Part Selection, Supply Chain, Errata & Cost](#2-phase-1--part-selection-supply-chain-errata--cost)
- [3. Phase 2 — Schematic Discipline & Intent Verification](#3-phase-2--schematic-discipline--intent-verification)
- [4. Phase 2b — Simulation, Corner Tolerances & Single-Fault Sweeps](#4-phase-2b--simulation-corner-tolerances--single-fault-sweeps)

---

## 1. Phase 0 — Requirements, Safety & Export Control Gate

1. **Complete the electrical net table:** Copy `assets/electrical-net-table.md` to `design/` and record reference node, working and peak voltage, continuous/peak current, `dv/dt`, `di/dt`, ambient `T_a`, insulation class, and minimum creepage/clearance for every critical node.
2. **Flag safety boundaries (product-domain to governing standard):**

| Product Domain | Primary Safety / Reliability Standards |
|---|---|
| IT / AV / consumer / IoT electronics | `IEC 62368-1` (ES1/ES2/ES3) |
| Industrial motor drives & power conversion | `IEC 61800-5-1`, `IEC 60204-1` / Machinery `(EU) 2023/1230` |
| Household appliances | `IEC 60335-1` (plus `-2-x` part) |
| Medical electrical equipment | `IEC 60601-1` (plus risk mgmt `ISO 14971`) |
| Automotive electronics | `ISO 26262` (functional safety), `AEC-Q100/-Q101/-Q200` |
| Li-ion / LiFePO4 battery packs & BMS | `IEC 62133-2`, `UN 38.3` (transport) |

   Flag mains AC, `> 60 V DC`, high-energy packs, medical, automotive, or high-current drives for qualified engineer sign-off in the gate report.
3. **Export control & dual-use compliance:**
   - Screen designs against **Wassenaar Arrangement** control lists, **US EAR / ITAR** (for US-origin silicon/software/content), **EU Dual-Use Regulation (EU) 2021/821**, and any applicable national defense/UAV/ESC export control list before committing to production.
   - Common dual-use triggers include high-power UAV/robotics ESCs, autonomous ground-vehicle electronics, radiation-hardened parts, cryptographic modules, high-speed ADCs/FPGAs, and navigation/IMU assemblies.
   - Always record the **control-list edition, official URL, and access/snapshot date** in `design/electrical-net-table.md` (and update it before release if regulations revise annually). Classification depends on end-use as well as ratings; request written legal/authority guidance when borderline.
4. **Capture the physical, environmental, and manufacturing envelope up front:** Enclosure interior dimensions, mounting holes, external connector edges, heatsink/cold-plate face, cable-lug diameters, target fab (e.g., JLCPCB), volume (1–5 prototypes vs. 100+ production), and **numeric environmental class** (operating/storage temperature, humidity/condensation, `IEC 60068-2-x` vibration/shock severity, IP rating, salt fog, target lifetime).

---

## 2. Phase 1 — Part Selection, Supply Chain, Errata & Cost

Open the manufacturer's primary English datasheet PDF for every active/critical part (third-party distributor copies are occasionally outdated or truncated).

- **Stock & lifecycle:** Verify **at least 3×** build demand in live stock across authorized distributors (DigiKey, Mouser, Arrow, Farnell/Newark, RS Components, LCSC); reject `sampling`, `NRND`, and `EOL` parts. **Populate the exact production MPN on prototypes** — otherwise the prototype validates a different board.
- **Same-name clones and suffix differences:**
  - Watch for third-party vendor suffixes in marketplace catalogs (e.g., `LM5164DDAR(TOKMAS)`, `IPT015N10N5(TOKMAS)`); verify exact manufacturer name and ordering code.
  - A single suffix letter alters electrical ratings: e.g., `UCC27517` vs. `UCC27517A` (negative input voltage withstand).
- **Voltage, temperature, and energy ratings:**
  - Check DC voltage ratings on automotive/power fuses: `MEGA 298` = 32 V DC vs. `MEGA 998` = 70 V DC (a 48 V bus requires the 70 V part).
  - Check temperature grade (vendor-dependent!): e.g., `LM393` (0–70 °C) vs. pin-compatible `LM2903` (onsemi −40 to +105 °C; TI/ST up to +125 °C).
  - Compare power MOSFET avalanche energy (`EAS`) **together with its test current** (`775 mJ @ 150 A` ≠ `481 mJ @ 31 A`).
  - **MLCC DC bias:** Verify effective capacitance at operating voltage from the vendor curve (a compact "10 µF" MLCC can drop to a few µF at 5 V DC).
  - **TVS clamp voltage:** Ensure `V_RWM >= V_op,max`. At the relevant surge current (`8/20 µs I_PP` or `IEC 61000-4-2` 1 ns ESD overshoot), verify single-stage **`V_C + return-path L·di/dt`** stays below the protected IC's absolute maximum. In two-stage clamping, the IC sees **`V_C2 + local L·di/dt`**, while the series resistor limits current via `I₂ = (V_C1 − V_C2) / R_s` (subtract the resistor drop, do not add it). Match junction capacitance `C_j` to high-speed signal bandwidth.
- **Input power & battery protection (high-energy / battery boards):**
  - **Reverse polarity:** P-MOSFET, back-to-back N-MOSFETs, or ideal-diode controller.
  - **Precharge & inrush:** Resistor + relay/FET precharge for large DC-bus capacitors (watch hot-restart risk if using an NTC); include a bleeder resistor for service safety. Size precharge/hot-swap FETs by **linear-mode SOA + pulse power + thermal stability (Spirito effect)**, not continuous `I_D`.
  - **Fuse `I²t` & breaking capacity:** Match DC voltage rating, safe **breaking capacity** against battery short-circuit current, and melting `I²t` against inrush energy; coordinate with **TVS surge energy**. Never protect a high-capacitance DC bus with a resettable PTC alone (`I_max = 15 A` PTCs fail shorted under `200–650 A` bus shorts) — specify a `>= 1–2 kA` DC melting fuse or an e-fuse.
  - **BMS:** Cell UV/OV, over-current, temperature, and balancing protection for Li-ion / LiFePO4 packs.
- **Component-class derating targets (re-verify at `T_max`):**

| Component Class | Typical Industrial / High-Reliability Target |
|---|---|
| **MLCC** | Working V `<= 50–60%` (verify effective C on DC-bias curve) |
| **Electrolytic** | Working V `<= 75–80%`; verify `I_rms` / ESR self-heating + Arrhenius 10 °C life |
| **MOSFET / IGBT** | `V_DS <= 75–80%`; `T_J <= 0.8 · T_J,max`; stay inside linear-mode SOA envelope |
| **Diode / TVS** | Reverse V `<= 80%`; verify pulse energy / `I_PP` and leakage at `T_max` |
| **Resistor** | Continuous power `<= 50%`; voltage `<= 75%` (use pulse-rated parts on surge paths) |
| **Connector / Relay / Fuse** | Continuous current `<= 70–80%`; verify DC breaking capacity & contact rise |
- **Optics / LED orientation and beam angle:**
  - Suffix letters change light direction (e.g., Vishay `VSMB2943SLX01` side-view vs. `GX01` gull-wing). Always inspect the mechanical drawing.
  - Confirm **half-angle vs. full-angle** beam specs (`IR26-61C` 20° full = ±10°; `VSMB2943` 25° half = 50° full). Evaluate worst-case target illumination with `cosⁿ(θ)`.
- **Silicon errata & bootloader pins:**
  - Read the **errata sheet** for every MCU and complex IC (e.g., avoid repurposing `JTRST` carelessly; **STM32G431 Rev Y ES0431 2.5.10** injected ADC trigger returns 0 on the first channel while regular ADC runs).
  - **Dual-ADC clock ceilings:** Simultaneous dual-ADC operation can lower the max clock ceiling; check the datasheet table at your `VDDA` (e.g., STM32G473 at 3.3 V caps at `52 MHz`, so `42.5 MHz` is safe — re-check at lower rails).
  - **Custom symbol-to-PDF and pin-map-to-firmware parity:** Compare every custom symbol's pin names/numbers against the datasheet text, and cross-check the PCB pin map against firmware headers/configs automatically.
  - **STM32 UCPD dead-battery & strapping tables:** Without `PWR->CR3 |= PWR_CR3_UCPD_DBDIS`, pins like `PB4` retain hidden 5.1 kΩ pull-downs on boot. Verify MCU strapping tables from the datasheet, never from memory (e.g., on ESP32-C6, `GPIO4/5` affect SDIO timing while USB-JTAG defaults via eFuse=0).
  - **Bootloader pin states (`AN2606`), RTC pins & high-Z leakage:** System bootloaders can pull specific pins high; weak `100 kΩ` pull-downs may fail to keep downstream MOSFETs off (size `<= 2.2–4.7 kΩ` and flash unpowered). Avoid driving enable pumps from low-current RTC/tamper pins (`PC13–PC15`, `3 mA` max) and verify `I_leak,max(T_max) × R_pull << V_IL,min` on high-impedance RC/enable nodes (e.g., `5 µA × 470 kΩ = 2.35 V` fails to release!).
  - **Isolated interface power:** Power isolated CAN/RS-485 transceivers via an onboard isolated DC-DC (`B0505S` + load R + TVS) rather than assuming bus cables carry power; check ±58 V bus-fault tolerance.
  - **Live/offline LCSC BOM audit:** Run `scripts/assembly_prep.py lcsc-check release/bom.csv --qty 100` (offline: `--mock-json`) to flag `(TOKMAS)` clones, MPN/package/R-C value/voltage mismatches, `< 3×` stock, and Pareto cost drivers.
- **Never trust library symbols or footprints blindly:**
  - Check pin numbers and pad numbers against vendor drawings: **KiCad 9 `Diode:BAV99`** labels pin 1 `"K"` when vendor drawings define pin 1 as anode.
  - Verify **XT60 / XT30** library footprints (pad 1 may be negative `−`).
  - Double-check top vs. bottom view mirroring, FPC top vs. bottom contact, and SOIC vs. SOP / metric vs. imperial dimensions.
- **Multi-region live cost, sourcing & AVL (4-tier Approved Vendor List):**
  - Do not lock sourcing to one distributor or region; follow the 4-tier compliant search ladder, canonical vendor URL patterns, and 4-region matrix in `08-global-sourcing-datasheets-and-research.md`, and run `scripts/datasheet_lookup.py urls <MPN>` or `bom-plan release/bom.csv`.
  - **BOM ambient ceiling:** Audit `min(T_part,max)` across the full BOM (USB connectors, PTCs, and switches often cap at `80–85 °C`) and derate rated ambient temperature by internal enclosure rise.
  - Apply Pareto: focus cost reduction on the top 20% of parts driving 70–80% of BOM cost. At low volumes, setup/feeder/freight/customs fees overwhelm unit-price deltas.
  - Assign every alternate a drop-in class: `drop-in` | `verify-datasheet` | `firmware-change` | `last-resort-brand`.
  - Keep live quoted prices (with date + currency) strictly separated from estimates.

---

## 3. Phase 2 — Schematic Discipline & Intent Verification

- **Human readability & block layout:** IC-centric functional boxes; signals flow **left to right**, power **top to bottom**; use **direct wires** inside blocks and net labels only between blocks or sheets (avoid net-label soup / "Where's Waldo" schematics).
- **KiCad wire splitting:** KiCad connects wires at endpoints; dropping a junction mid-segment alone is unreliable. Split wires cleanly at junctions, pins, and labels.
- **Classic schematic pitfalls checklist:**
  - Do not sprinkle `PWR_FLAG` everywhere to mask missing regulators.
  - Watch hidden power pins accidentally binding to global nets.
  - Check swapped pairs: `UART TX/RX`, `SPI MOSI/MISO`, `SWDIO/SWCLK`, `USB D+/D−`, `RGMII TX/RX`.
  - Add pull-ups on `I2C` and open-drain lines; calculate total parallel pull-up resistance when multiple breakout modules share a bus.
  - Check logic-level thresholds (e.g., 3.3 V driving 5 V `WS2812` `V_IH = 3.5 V`) and **back-powering** (idle-high UART/signals feeding a powered-down IC via ESD diodes).
  - **USB-C:** Place **two separate 5.1 kΩ resistors** (one on `CC1`, one on `CC2` — never shared); keep `VBUS` cap `<= 10 µF`; verify ESD array pin mapping (e.g., `USBLC6-2SC6`); watch `27 Ω` vs. `27 kΩ` typos.
  - **Strapping / boot / reset:** No floating pins; never attach actuators/MOSFETs to pins that toggle during boot; use **0 Ω resistors** instead of hard wires on configuration pins; check whether debug/SWD stays powered in sleep.
  - **Testability:** Add test points on every power rail and key signal with nearby GND clip loops for scope probes.
- **Power sequencing:** On multi-rail systems, document `EN → PGOOD → nRESET`, monotonic ramp-up, power-down order, and I/O-before-core ESD back-powering / CMOS latch-up risk.
- **Regulator / DC-DC stability:** Verify LDO headroom and output-cap ESR window, buck/boost **phase margin** (target `>= 45–60°`), inductor `ΔI_L` and `I_sat` at `T_max`, input-cap `I_Cin,rms`, minimum load, and `scripts/pcb_calc.py buck` / `filter`.
- **Mandatory checks beyond ERC:**
  1. **Netlist intent test (`design/intent.json`, schema: `assets/netlist-intent-schema.md`):** Assert `must_connect`, `must_not_connect`, and `must_be_open` against exported netlists via `scripts/intent_check.py` (KiCad XML; equivalent mapping for EasyEDA/Altium). Real boards have shipped DRC=0 with 5 silent net merges or 4 disconnected motor outputs that only intent checking caught.
  2. **Logical & electrical checks:** Conflicting outputs, fighting pull-up/down resistors, redundant/unused parts, reversed diodes, LED currents, single-pin nets, footprint existence, and pin-to-pad number parity.
  3. **Fixed vs. adjustable regulator mix-ups** and over-voltage / reverse-polarity paths.
- **Board graph (`design/board-graph.json`, schema: `assets/board-graph-schema.md`):** Single calculators only answer the question someone thought of asking. `scripts/board_graph.py` starts from the netlist instead: `draft` finds regulators, fuses, clamps, and loads; `check` demands datasheet limits with a source, solves the whole supply as one circuit at the lowest and highest input, calculates every block, and lists each part, rail, and question that is still open. An older `blocks.json` is converted with `import-blocks`.
  - **Order matters:** a load that is missing at the bottom makes every fuse, inductor, and trace above it look safe. Fix `MISSING` lines before reading any `OK`.
  - **Estimates are weaker than curves:** textbook conduction and transition loss missed up to half of the loss of a `100 V` buck at high input voltage, because the capacitive switching loss scales with `V_in²`. Read the efficiency at your voltage and load from the datasheet curve when there is one.
  - **Not covered by formulas:** phase margin, load transients, EMI, FET SOA, and surge energy. Simulate or measure them and attach the evidence.

---

## 4. Phase 2b — Simulation, Corner Tolerances & Single-Fault Sweeps

The primary portable simulator is the **`ngspice` CLI**. For Python bindings, the shared library name varies by OS: macOS `libngspice.dylib`, Linux `libngspice.so`, Windows `ngspice.dll` (LTspice/QSPICE are alternatives on Windows/macOS; LTspice has no official Linux release).

- **Corner tolerance analysis (`scripts/pcb_calc.py divider`):** Calculate thresholds and output voltages across **worst-case datasheet columns** and min/max resistor/reference corners (an assumed ±1.2% rail often spans ±2.7%).
- **Single-fault sweeps:** Open and short **every resistor, capacitor, diode, and gate** in safety / E-stop chains sequentially.
  - **Dual-channel E-stop independence rule:** Channel 2 must **never** merge with Channel 1 through an input diode or a **shared final logic gate** — a stuck-high gate kills both paths simultaneously! Route Channel 2 to pull down the enable node *after* the gate using an independent transistor (with a series resistor from the gate output), keep Channel 2's buffer out of any IC shared with external inputs, read both contacts separately in the MCU (latch fault on mismatch), and test the backup path periodically.
- **Normally-closed (NC) limit-switch / interlock circuits:** In NC wiring, `0 V` reads as safe; any stuck-at-0 fault enables motion, and ESD upper diodes can dump 24 V onto 5 V. Give **each input its own series diode** (a shared diode lets an unpowered 5 V rail pull open contacts to `0`), use 100 V N-MOSFET level isolation, place **two series MLCCs** for ESD (a single cracked cap shorts safely + 2× voltage rating), and add an **inductive load-dump TVS** (`SMAJ58CA`, etc.) if load power can run independently of the battery.
- **Secondary-function check (suggestion filter):** Whenever a reviewer suggests changing one component value, check that component's *other* roles. Example: enlarging a hiccup short-circuit timer cap from `4.7 nF → 100 nF` lengthens retry delay but slows trip time from `7 µs → 68 µs` (pulse energy `7.4 mJ → 75 mJ`); increasing the **charge resistor** (`1 MΩ → 3 MΩ`) lengthens retry while keeping trip speed unchanged.
- **Gate-drive current & ringing:** Do not accept arbitrary gate-drive numbers; measure MOSFET `V_DS` peak in simulation (e.g., 150/300 mA rang to 100 V while 50/200 mA stayed safe).
- **USB 5 V / hot-plug surge simulation:**
  - Cable inductance + ceramic caps can ring a 5 V rail to **7.1–7.9 V** on plug-in → use higher-`V_in` parts instead of 5.5 V-limited chips.
  - A 54 µF input bank draws 23 A inrush → P-MOSFET + `100 nF` gate-to-source + **`100 kΩ` gate-to-GND** soft-start limits current to **0.78 A** after the first 20 µs.
  - Contact bounce leaves the gate cap charged (16.6 A returns) → a gate-to-GND diode (anode GND, cathode gate) cuts it to **~5.4 A / 8 µC**. **Avoid Schottky here:** default SPICE models hide leakage (`~1 µA`), whereas hot Schottky leakage (`> 200 µA`) exceeds `100 kΩ`'s `50 µA` bias and balloons charge to `350 µC`. Simulate leakage at `T_max` and use `1N4148WS`.
  - Soft-start secondary loads (e.g., radar modules) to avoid dipping the shared 5 V rail.
  - **Never skip the first 20 µs** of the simulation window — the main transient lives there.
- **Prove the triggering event happened:** A simulation that reports "0 A, PASS" because the MOSFET never turned on proves nothing. Assert the expected trigger event occurred in every scenario.
