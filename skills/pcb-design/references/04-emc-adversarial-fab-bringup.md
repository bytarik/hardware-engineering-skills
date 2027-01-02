# 04 — Phases 7–10: EMC, Adversarial Review, Fab & Bench Bring-Up

## Table of Contents
- [1. Phase 7 — EMC, ESD & High-Voltage Pre-Compliance](#1-phase-7--emc-esd--high-voltage-pre-compliance)
- [2. Phase 8 — Independent Adversarial Review & Mutation Testing](#2-phase-8--independent-adversarial-review--mutation-testing)
- [3. Phase 9 — DFM/DFA/DFT & Hash-Locked Release Package](#3-phase-9--dfmdfadft--hash-locked-release-package)
- [4. Phase 10 — Virtual Board Testing & Bench Bring-Up Sequence](#4-phase-10--virtual-board-testing--bench-bring-up-sequence)

---

## 1. Phase 7 — EMC, ESD & High-Voltage Pre-Compliance

1. **EMC checklist in 18 groups.** The grouping and its two-letter names follow the 44 rules of [kicad-happy](https://github.com/aklofas/kicad-happy) (`analyze_emc.py`, MIT, Andrew Klofas). Scripts here calculate only a part of it: gaps under signals (`pcb_audit.py return-path`), capacitor distance (`decoupling`), fast nets beside a noisy pour (`noisy-plane`), vias beside clamps (`esd-ground`), the hot loop of a converter (`board_graph.py`), and limits, skew, and PDN impedance (`pcb_calc.py`). **Read the rest by hand and say so in the report.**
   - `GP` (ground plane integrity, slot crossings, fragmentation), `DC` (decoupling distance/vias), `IO` (filter & GND-pin ratio), `SW` (switching harmonics, SW copper area, hot loop), `CK` (outer-layer/long clocks, crystal GND), `VS` (**via stitching pitch `<= λ_eff / 20`**, where `λ_eff = c / (f_max · √ε_r,eff)`; e.g., at 1 GHz on FR-4 `ε_r,eff ≈ 3.8`, `λ_eff ≈ 154 mm` → pitch `<= 7.7 mm`, tighter at edges/connectors; note `λ/10` rules are looser pre-screens), `SU` (stackup adjacency), `DP` (diff skew/CM/layer change), `BE` (edge clearance, guard ring), `PD` (PDN anti-resonance), `RP` (layer-transition return vias), `XT` (`3H` crosstalk), `EF` (input-filter cutoff), `ES` (TVS placement & GND vias), `TH` (MLCC DC-bias SRF shift, ferrites near heat), `SH` (connector aperture resonance), `EE` (enclosure/board resonance), `ML` (sensitive analog within 15 mm of unshielded inductors).
   - *Limitation:* Analytical pre-screen only — does not replace 3D EM simulation or accredited EMC chamber testing.
2. **Emission limits (FCC / CE) & immunity matrix:**
   - Run `scripts/pcb_calc.py emc --standard fcc-b|cispr32-b` (`cispr32-b` / EN 55032 Class B: 3 m 30–230 MHz **40**, 230–1000 MHz **47 dBµV/m**; 10 m **30 / 37 dBµV/m**; conducted 0.15–0.5 MHz QP 66→56 / AVG 56→46, 0.5–5 MHz 56/46, 5–30 MHz 60/50 dBµV).
   - **Immunity pre-check:** **IEC 61000-4-2** (ESD ±4/8 kV contact, ±8/15 kV air), **IEC 61000-4-4** (EFT/Burst ±1–2 kV), **IEC 61000-4-5** (Surge ±1–2 kV DM/CM), **IEC 61000-4-6** (conducted RF).
3. **Surge & ESD clamping path (two-stage coordination):**
   - Place the TVS and entry ceramic **immediately at the connector**, embedded in the power flow, with **at least two GND vias within about 1.2 mm of its ground pad** (`scripts/pcb_audit.py esd-ground`). One via is roughly `1.2 nH`: at `15 A/ns` it adds about `18 V` to the clamp voltage, and every extra `10 nH` of track adds `150 V`. A distant or single-via TVS passes DRC while failing in the field.
   - Ensure `V_RWM >= V_op,max`. For single-stage clamping, **`V_C + return-path L·di/dt`** stays under the IC's absolute maximum. For two-stage clamping, **`V_C2 + local L·di/dt`** stays under the limit while `R_s` limits current via `I₂ = (V_C1 − V_C2) / R_s` (subtract the `R_s` drop, do not add it).
4. **Y-capacitors, chassis earth & CM return (isolated / mains-powered boards):**
   - Use safety-rated **Y1** (reinforced) or **Y2** (basic) capacitors within the **IEC 62368-1** touch/leakage current budget, and reserve **DNP chassis earth / Y-cap (`250 V+`) / `0 Ω` pads** from `GND` and `VBUS` (plus an optional plated mounting hole) so EMC lab failures have a tuning hook.
   - Provide short, wide CM return paths across primary–secondary and secondary–chassis; keep copper cleared beneath CM chokes; size **X1/X2** input-cap discharge per **`IEC 62368-1:2023 §5.5.2.2`**: Type A (IEC 60320 plug) measured at **2 s**, Type B (industrial IEC 60309) at **5 s**, meeting **ES1** (normal) / **ES2** (instructed & single-fault) limits (discharge resistors complying with **§5.5.6** qualify for single-fault exemption). Terminate cable shields 360° to chassis earth.
5. **High-voltage creepage, clearance, CTI, altitude & conformal coating:**
   - Compute via `scripts/pcb_calc.py creepage` (`IPC-2221B` Table 6-1 — verify against `IPC-2221C` — plus **`IEC 60664-1:2007`** Tables F.4/F.2 + Table A.2 altitude factor: 3000 m `1.14`, 4000 m `1.29`, 5000 m `1.48`, **applied to clearance ONLY, never to creepage!** In `IEC 60664-1:2020`, verify creepage in Table F.5 and altitude in Table F.10).
   - **Milled slot rule:** Slots narrower than **0.25 mm** (PD1) / **1.0 mm** (PD2) / **1.5 mm** (PD3) do not extend creepage per IEC 60664-1 (treated as bridged). Keep copper `>= 0.5–1.0 mm` back from slots and board edges; keep internal thermal planes away from HV traces.
   - **Conformal coating:** Reducing pollution degree requires **IEC 60664-3** qualification plus verified thickness/continuity; standard solder mask is never safety insulation.

---

## 2. Phase 8 — Independent Adversarial Review & Mutation Testing

The designer cannot approve their own work; the assumption that created a defect also creates the check that misses it.

- **A. Fresh Independent Reviewer Protocol:**
  1. Write the **exit criteria** before review starts.
  2. Hand a fresh reviewer (no prior design history) the list of already-checked items with *"do not merely re-approve these"*; have them research the relevant docs and generate board-specific questions first.
  3. Run the reviewer strictly read-only; require them to **try to falsify each of their own findings** before reporting.
  4. Audit coverage in Round 1 (every pin vs. datasheet, every footprint vs. drawing, every supply pin decoupled, power copper, mechanics). If anything is missing, run **Round 2** immediately and present one consolidated change list.
  5. **Fixes introduce new bugs:** After applying fixes, perform one final read-only pass asking: *(1) did the fix close the issue end-to-end? (2) does the same defect class exist elsewhere? (3) was any written rule violated?* *"No real defect found"* is a valid verdict.
- **B. Second-Model Adversarial Critique (`review_packet.py` pattern):**
  - When a second independent model is available, brief it as an **adversarial reviewer**: *(1) no praise or filler — find evidence-backed reasons to reject; (2) list the 3 weakest spots first; (3) never trust supplied numbers — independently recompute at least 2 critical values; (4) challenge prior approvals; (5) attach location, metric, falsification test, and confidence % to every finding — never invent bugs.*
  - Sequence: start with a **full-system view** (goals, schematic, code, measurements, pass/fail criteria — catches cross-layer mismatches), then **narrow quantitative questions** (formula, result, limit, verdict). Embed source files programmatically instead of paraphrasing.
  - Close every objection with math, `ngspice`, or primary datasheet citations; either side may withdraw a claim.
  - **A second model inherits your mistakes:** it will build a confident, well-calculated case on a wrong input. A reviewer once ranked "CAN port has no ESD protection" as the most dangerous finding because our own rule did not recognize two protector part numbers. Hand over raw netlist lines, not conclusions; label tool findings as unverified; re-check the premise before the reasoning.
  - **Two reviewers, two duties:** in development share everything and argue until both agree; in a blind test give the second one raw files only, never your rules, results, or suspicion. Mixing the two makes the score worthless.
  - **Hunt false alarms as hard as misses:** run a new rule on boards known to work. If a good board fails, the rule is wrong until the datasheet says otherwise. Withdraw a wrong finding in writing, with the reason.
  - **Learn from corrected boards:** public projects keep the revision before and after a real fault. A check that reports the old one and is silent on the new one has proved more than one on invented faults; a check written after reading the fix is no blind result.
  - **Ask for evidence, not opinions:** accept an objection only with the line or part it concerns and a calculation; reviewers also quote textbook numbers from memory. Give raw data and the difference to the previous revision, not your verdict, and review code and physics in separate rounds.
  - **State the context exactly:** an inverted signal polarity or a wrong rail maximum in the brief produces a page of false defects.
- **C. Tool Blindness & Mutation Testing:**
  - **Known faults measure plumbing; blind faults measure detection.** Let a reviewer who has not seen the rules pick faults on a board that did not shape them, run once, and publish that raw score. Results after adding rules for those same faults no longer count as blind.
  - **Always print coverage:** "0 violations" with 38% of capacitors checked is not a pass. Treat `UNCHECKABLE` as open work.
  - **When two methods disagree, stop:** recount with an independent path (e.g., Gerber geometry vs. CAD polygons) before reporting either number.
  - **Inject an intentional defect into every green custom check or test** and prove it fails. When adding a regression test, prove the pre-fix code fails it.
  - **Verify raw fabrication outputs, not 3D renders:** Holes exist only in drill files; pads exist only in copper Gerbers.
  - **Visually inspect plots part-by-part:** Distant TVS diodes and traces crossing antenna keepouts are often caught immediately by eye.
- **D. Verify Calculations from Several Sides:** Repeating the same formula in a second tool proves nothing. Pick checks that can disagree.
  - **Section first, then the whole:** check every block alone, then solve the board as one circuit. Conservation is the cheapest independent check: power in must equal loads plus losses, and a gap means a block is missing, looped, or counted twice.
  - **Test an estimate on data it was not tuned with:** a regulator loss formula looked plausible but was half the measured loss at `72 V` input. After adding the missing `V²` term from one datasheet curve, a second regulator's curve still showed it up to 20% low, so it now carries a stated margin.
  - **Simulate until it is settled:** output ripple read during start-up ringing came out five times too high. Check that two later time windows give the same number.
  - **Use a faulty and a corrected revision as a test pair:** a useful check finds the known faults in the first and is quiet on the second. A finding that disappears on a finer grid was noise.
  - **Look for silent passes:** a zero limit, a reversed range, an empty list, a skipped group, or a result that is computed but never printed must end as `UNCHECKABLE`, not as clean.
  - **Remove each guard once:** if no test fails, the test does not protect it (`run_tests.py --mutate`).
  - **A new check starts as experimental.** Its first version usually carries several real errors while its own tests are green, because rule, test, and expected value come from the same mind. It becomes a gate only after an adversarial review ("find an input that wrongly passes") and a blind round on faults someone else picked. Track one number: the share of blind faults caught on the first run.
  - **Stop at uncertainty:** the common cause behind most false results is filling a gap with something plausible to reach green. Missing input ends the calculation, an unverified number is labelled as an estimate, and a claim never says more than its evidence.

---

## 3. Phase 9 — DFM/DFA/DFT & Hash-Locked Release Package

1. **Final DRC gate (verified on KiCad 9.0.0):** Refill zones first (GUI `B` or `pcbnew.ZONE_FILLER`; note `--refill-zones` does not exist in KiCad 9.0.0). Then run:
   ```bash
   kicad-cli pcb drc --format json --schematic-parity --severity-all --all-track-errors --exit-code-violations -o design/gates/drc.json board.kicad_pcb
   ```
   Because `--severity-all` returns **exit code 5 even on warnings**, decide from the JSON summary via **`scripts/drc_audit.py drc design/gates/drc.json`** requiring `errors = 0`, `unconnected = 0`, `schematic_parity = 0`, and reviewing every critical warning (`copper_sliver`, `connection_width`, `via_dangling`, `starved_thermal`, `holes_co_located`, `hole_to_hole`; documented waivers via `--waive`).
   - **Package consistency:** Write releases to versioned directories (e.g., `release-v0.8/`) without silently overwriting prior outputs. Run **`scripts/drc_audit.py gerber-match board.kicad_pcb release/gerbers.zip`** (line-by-line copper parity vs. fresh export) and **`scripts/drc_audit.py bom-cpl-match release/bom.csv release/cpl.csv --hand-solder release/hand-solder.csv`** (1:1 part parity).
2. **SHA-256 revision lock (`scripts/gate_state.py manifest`):**
   - Lock fabrication output (Gerber/ODB++/IPC-2581/drill), BOM, CPL, design sources, and optional firmware binary (`--firmware-file`) under one revision hash in `design/release-manifest.json` (`--strict` enforces Phase 0–8 `PASS/NA`, intact evidence hashes, `manual_browser_edit = False`, matching `rev`, and 3 distinct artifact classes).
   - Run `verify-manifest` and `verify-evidence` cleanly before placing any order (preventing ordering Rev 0.8 with Rev 0.7 Gerbers/BOM!).
3. **Assembly, CPL & DFT checks:**
   - **Pick-and-place CPL (KiCad 9.0.0 defaults to inches!):** Always pass explicit flags (add `--exclude-fp-th` for SMD-only assembly; keep Gerber and drill origins identical):
     ```bash
     kicad-cli pcb export pos --format csv --units mm --side both --exclude-dnp --use-drill-file-origin -o release/pos-kicad.csv board.kicad_pcb
     ```
   - **Rotation & centroid offsets (`scripts/assembly_prep.py cpl-fix`):** JLCPCB orientation differs **90–270°** from KiCad depending on package, and some footprints place origin at pin 1 instead of centroid. Run with `--pcb board.kicad_pcb --orientation-out release/orientation-check.csv` to apply centroid offsets, reject inch-scale files, and produce a pin-1/cathode compass checklist to verify line-by-line in the assembly preview.
   - **Solder paste & mask:** Window QFN exposed-pad paste; remove paste from edge connectors and test points; hold solder mask dam **`>= fab minimum + margin`** (typically **0.08–0.10 mm / 80–100 µm** for standard green mask; wider for white/black/matte; NSMD pads for fine pitch).
   - **DFT / ICT / FCT / pogo pads:** Test pad diameter `>= 0.9 mm`, center pitch `>= 1.77 mm`, clearance to tall parts `>= 5 mm`, no mask, no paste; add programming pogo array (`VCC/GND/SWD/BOOT/RESET`), fixture tooling holes, JTAG Boundary Scan, ICT coverage, and FCT plan (see `07-motherboard-npi-manufacturing-ci.md`).
   - **Fiducials, panelization & fab capability gate:** Asymmetric fiducials on both sides; rail/tooling holes and V-cut/mouse-bite orientation (parallel to MLCC bend axis). Confirm against the fab capability table: **PTH aspect ratio** (typically `<= 8:1` standard), **copper-to-edge** (`>= 0.3–0.5 mm`), **hole-to-edge**, fine-pitch mask sliver, THT wave/selective-solder shadowing & press-fit, and **bow & twist / reflow warpage** (`<= 0.75%` SMT / `<= 1.5%` general, IPC-6012).
   - **Silkscreen & assembly drawing:** Revision, date, board name, serial-number box, function/polarity/max-voltage labels at every connector (`>= 1.0 mm` height / `0.15 mm` stroke for key text); no ink on pads/holes/vias; mirrored bottom text verified; labels moved outside dense clusters. Ship a **numbered assembly drawing PDF** when dense boards omit R/C designators on silkscreen.
  - **Mechanical lugs & mating plugs:** Document M4/M5 power-lug size, spring washer, tightening torque, and post-thermal re-torque (FR-4 creeps under bolt load; prefer soldered PEM power studs for vibration); verify mating-plug shroud bodies clear the PCB edge before freezing connector placement.
   - **Open vias in soldered pads:** run `scripts/gerber_audit.py open-vias release/gerbers.zip` on the exact files being ordered; `--filled-capped` is allowed only with written IPC-4761 Type VII confirmation.
   - **BOM hygiene:** Strip mounting holes, test points, solder jumpers, wire pads, and DNP entries from the assembly BOM.
4. **Physical & independent output checks:**
   - **1:1 paper fit print:** Print the board at true 1:1 scale and physically place connectors/components on the sheet.
   - **Independent Gerber viewer:** Inspect outputs outside KiCad for missing inner layers or empty pours.
   - **EQ / production-file diff:** Compare returned fab production files pixel-by-pixel against your submitted Gerbers.
   - **Order-day part substitution:** Changing even one part requires re-checking orientation/polarity and reopening `phase9_fab_package` / `phase10_bench_bringup` (use `--change part` if the MPN changes). **Never order hundreds of boards on the first spin.**

---

## 4. Phase 10 — Virtual Board Testing & Bench Bring-Up Sequence

### A. 3-Layer Pre-Hardware Embedded Verification (Unicorn / Digital Twin)
- *Applicability:* Mark only this sub-item `NA` (with justification) on pure-analog/non-firmware boards; retain static/SPICE checks.
- **Three layers (all required for firmware boards):** (1) **Host pure logic** under `ASan/UBSan` + millions of randomized frames/steps + `fault × condition` stress matrix (confirm pre-fix code fails the same bound); (2) **Unicorn/QEMU real ELF** coupled to a physics model (motor, battery, thermal, brake) + **separate interrupt vector table & boot test**; (3) **Intentional-fault mutation testing** + check for code swallowed inside `//` end-of-line comments.
- Pitfalls: ensure the main loop never clears an interrupt-latched fault (test both *"did it trip?"* and ***"did it spuriously re-enable?"***); a sleeping current sensor outputs `0 V`, not `0 A` (mid-scale `VREF/2` reads fake high amps); test every fault mode's output independently; derive current-sense sign from the datasheet formula (e.g., `DRV8353`).
- **Simulation must prove the event happened and conserve energy:** assert that the vehicle moved or the shaft really locked before the fault; a transistor that "absorbs" negative energy is a solver artifact (tighten tolerances), and energy must use the device's own current, not the cable's (`310 mJ` vs. the correct `4.8 mJ` in one short-circuit study).
- **Protection chains need a latent-fault sweep:** open and short every part in turn. A single open resistor can silently disable an emergency stop; add an independent second read-back, latch on disagreement, and exercise the backup path on every use.
- Validate the test harness itself: inject a known bug, clear stale binaries if compilation fails, and update test timeouts when thresholds change.

### B. First-Board Bench Bring-Up Sequence (Template: `assets/bench-bringup-checklist.md`)

| Step | Test | Method / Setup | Pass Limit (Example / Criterion) |
|---|---|---|---|
| **1a** | **Unpowered short check** | All power rails → GND (**low-voltage DMM only**) | No short circuit |
| **1b** | **Insulation resistance** *(barriers only)* | Test each barrier separately: **primary ↔ secondary** and **power stage ↔ chassis/heatsink**. Bridge all nets on the same side of the barrier together (preventing internal ΔV), **disconnect TVS/MOV parts spanning the barrier**, and account for Y-caps (settling) and bleeder resistors (parallel R). Voltage: 250 VDC (`<= 50 V`), **500 VDC** (50–500 V), 1000 VDC (`> 500 V`); `< 5 mA`, 60 s | Insulation **`> 10 MΩ`** |
| **1c** | **Safety type tests** *(mains / industrial; `NA` on barrierless SELV)* | **AC Hi-Pot** (~1.5–3 kV AC / 60 s per insulation class), **PE continuity** (`< 0.1 Ω @ 25 A`, Class I earthed only), HV partial discharge/corona. Use DC equivalent (`√2 · V_AC`) if Y-caps remain connected; **disconnect MOV/TVS/GDT devices first** (DC conducts them too!). Measure bare-board creepage *before* assembly, and energized touch/Y-cap leakage *after* Step 2. Performed by qualified personnel | Applicable standard limit *(mandatory before `phase10_bench_bringup` `PASS` on mains/industrial boards)* |
| **2** | **Power rails, protection & sequencing** | Verify reverse-polarity/precharge; bring up USB/aux first, then main supply (e.g., 24 V, **0.2 A current-limited**) → measure all TPs + scope capture of **rail sequencing, monotonicity, `PGOOD`/`nRESET`** | Every rail within ±2–3%; external 5 V `< 0.1 V` when off; **always test from the board's own main input, not USB alone** |
| **3** | **Isolated rails & comms** | CAN / RS-485 / UART transmitting simultaneously | Isolated 5 V inside band (e.g., 4.5–5.5 V), clean frames |
| **4** | **Emergency-stop / safety paths** | Test each channel **independently** (hold the other forced-inactive) | Each channel trips alone within target time (e.g., 0.3–0.8 s) |
| **5** | **Main switch turn-off** | `V_BUS`-to-GND: short GND spring probe. **High-side `V_GS`: differential/isolated probe ONLY** (grounded probe clips short the bus to earth!) | Target turn-off time (e.g., `< 100 µs`) and safe peak voltage |
| **6** | **Full-load phase peak** | Low-side MOSFET `V_DS` at full load | Below rated limit (e.g., `< 85 V`); fit snubber if exceeded |
| **6b** | **Double-pulse, DESAT short-circuit & SOA** *(high-current power stages)* | Double-pulse rig + current probe + precharge/hot-swap FET | Trip time (µs) `<` FET withstand; within linear-mode SOA |
| **7** | **Brake clamp & short-circuit retry** | Comparator outputs and current sensor | Correct trip/reset thresholds and retry interval |
| **8** | **Extended thermal soak** | Full load until **thermal equilibrium (`ΔT/Δt < 1 °C / 5 min`, minimum 20–60 min)**, thermal camera + on-board NTC | Calculated **`T_J <= 0.8 · T_J,max`** (`pcb_calc.py therm` / `reliability`); NTC vs. `T_J` delta logged |
