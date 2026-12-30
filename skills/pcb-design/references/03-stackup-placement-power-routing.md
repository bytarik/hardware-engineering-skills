# 03 — Phases 3–6: Stackup, Placement, Power/Thermal & Routing

## Table of Contents
- [1. Phase 3 — Locking Stackup & Fab Design Rules](#1-phase-3--locking-stackup--fab-design-rules)
- [2. Phase 4 — Floorplan, Placement & Off-Board Mechanics](#2-phase-4--floorplan-placement--off-board-mechanics)
- [3. Phase 5 — Power, Ground, Vias & Thermal Architecture](#3-phase-5--power-ground-vias--thermal-architecture)
- [4. Phase 6 — Intentional Routing Order & Post-Route Physics](#4-phase-6--intentional-routing-order--post-route-physics)

---

## 1. Phase 3 — Locking Stackup & Fab Design Rules

1. **Before drawing a single trace**, enter the fab's named stackup (e.g., JLCPCB `JLC04161H-7628`, `2116`, or `3313`) into the board file.
2. **Read fab defaults — never assume:**
   - Standard multi-layer inner copper defaults to **0.5 oz** at many fabs (1 oz costs extra and must be explicitly selected).
   - For **2 oz outer copper**, enforce `>= 0.254 mm` THT annular ring and `>= 0.15 mm` min trace/space.
   - Copper weight and surface finish (HASL/ENIG) inside the CAD file must match the fabrication order screen.
3. **Design rule lock (`.kicad_dru`; EasyEDA Pro / Altium equivalents in `05-eda-pitfalls-and-tooling.md`):**
   - In KiCad custom rules, `A.Parent.Reference` may silently fail to match; use **`A.memberOfFootprint('J17')`**.
   - Verify the rule file is actually loaded once with a temporary sentinel warning rule.
   - If class clearances collide with fine-pitch IC pads (e.g., INA226), separate trace clearance (e.g., 0.2 mm) from zone-pour clearance (e.g., 0.3 mm) instead of loosening and forgetting the global rule.
   - **KiCad save netclass pitfall:** GUI/API saves can reset custom netclasses; re-apply rules before final zone refill and DRC.
   - **`Edge.Cuts` inverted inner-corner arc pitfall:** Negative sweep angles on inner corners can draw a 270° outward lobe that DRC misses → enforce a single closed contour + area check (`scripts/pcb_audit.py density` flags arcs `> 185°`).
   - Account for solder mask impact on controlled impedance (or open mask over RF traces) and note impedance requirements on the fab drawing.
4. **BGA / HDI stackup & IPC-4761 Type VII (POFV):** Dog-bone (`>= 0.8 mm`) vs. filled-and-capped via-in-pad (`<= 0.5 mm`), microvia aspect ratio, and staggered vs. stacked rules are detailed in `07-motherboard-npi-manufacturing-ci.md`.

---

## 2. Phase 4 — Floorplan, Placement & Off-Board Mechanics

Placement determines roughly **80%** of board quality; when a router struggles, fix placement instead of tweaking router settings.

- **Placement order:**
  1. Fixed mechanics: edge connectors, mounting holes, buttons/LEDs on accessible edges, heatsinks, and antenna edge.
  2. High-`di/dt` commutation cells and hot loops (`C_IN`, switches, inductor).
  3. Gate drivers adjacent to MOSFETs: **rotating the driver 180° to align phase order with pin order** and leaving a component-free routing lane in front of the driver clears severe routing jams.
  4. Kelvin sensing and protection (TVS directly at the connector entry, input ceramic immediately beside it).
  5. Analog / digital / power physical partitioning over one solid GND plane.
  6. Decoupling capacitors **<= 2 mm** from the target pin with adjacent GND vias (do not relax this limit to 15 mm).
- **Mandatory proximity rules (`scripts/pcb_audit.py proximity` + `assets/proximity-resistance-schema.md`):** Encode filters, feedback dividers, crystals, regulator caps, TVS diodes, and shunt pairs in JSON. Penalties should activate only beyond the limit (otherwise parts fight for space). **Any component absent from the rule list is unverified.**
- **Surface density balance (`scripts/pcb_audit.py density`):** Avoid crowding components into one corner; separate hot components; keep per-cell pad/part density below **55–60%** to preserve routing channels.
- **Off-board physical objects (invisible to DRC):**
  - **Screw heads, washers & metal standoffs (`scripts/pcb_audit.py mounting-holes`):** e.g., an M4 washer radius of 4.5 mm plus `>= 0.5 mm` play requires **`>= 5.0 mm` outer-layer copper-free radius** (add creepage/clearance for HV). Solder mask is never insulation.
  - **Cable lugs:** Model lug tongue and exit corridor against adjacent nets (a `BATT−` lug can rotate onto `BATT+`). On tight M5 lugs (~22.5 mm pitch), require anti-rotation ribs/covers and heat-shrink tubing.
  - **Daughterboard / mezzanine mating (`scripts/pcb_audit.py board-mate`):** Verify `+180°` orientation flip on bottom-mounted headers and pin-1 world-coordinate alignment; check **Z-clearance** (`standoff_height − bottom_component_height − 2.2 mm THT lead >= 1 mm`), keep MLCCs clear of high-strain standoff zones, and verify mirrored bottom silkscreen labels match the exact pins beneath them.
  - **Identical mating connectors:** Differentiate plugs whose swap could compromise safety using distinct pin counts or keying; where unavoidable, choose swap-tolerant pinouts (`NC, S1, S2, GND`).
- **Antennas, mmWave radar radomes & thermal peninsulas:** DRC knows nothing about RF fields or thermal conduction. Keep **all layers copper-free** under and around RF antennas. For **24 GHz mmWave radar**, keep radome ABS thickness near `~3.9 mm` or `< 1 mm` with `12.4 mm ± 1.2 mm` air gap (`λ/2 = 6.2 mm` multiples) and non-metallic UL94 V-0 plastic. Isolate temperature sensors (e.g., SHT40) on a copper-free, slotted **thermal peninsula**.
- **Assembler limits come before placement:** DRC does not know the assembly line. Look up the chosen assembler's minimum board/panel size, component-free rail, fiducial-to-edge distance, and connector overhang rules first *(example, checked 2026-12: JLCPCB Standard PCBA lists `70 × 70 mm` minimum and `5 mm` rails; its Economic tier differs)*, then run `scripts/pcb_audit.py assembly-limits` with those numbers.
- **Mechanical stress & vibration:**
  - Keep **MLCCs** away from V-cut lines, mouse-bites, and mounting screws; orient them parallel to the board bend axis to reduce flex cracking.
  - Check natural resonant frequency on large boards (e.g., a 216×142 mm 6-screw plate resonated at 68–86 Hz; adding one center support raised it to 131 Hz).
- **Grid & courtyard discipline:** Align 0.5 mm-pitch ICs cleanly to routing grids (a 0.05 mm shift can resolve routing conflicts). Check **courtyards**, not just pads, when searching for space. Physically measure clone-module row spacing (e.g., 22.86 mm vs. 25.4 mm) when datasheets conflict.

---

## 3. Phase 5 — Power, Ground, Vias & Thermal Architecture

- **Plane connections (Solid vs. Thermal Relief):**
  - Use **solid** connections on high-current and heatsinking pads/vias.
  - Use balanced **thermal relief** on small 2-pin SMDs and hand-soldered pads to prevent tombstoning and cold joints.
  - Match copper mass on both pads of small passives; inspect and fix `starved_thermal` DRC warnings.
- **Thermal vias & fabrication reality:**
  - Standard QFN / power-pad array: **0.3 mm drill / 1.0 mm pitch**. TI SLVA959B §2.5 suggests **0.2 mm (8 mil) drill / 0.5 mm (20 mil) pad** to curb solder wicking *(caution: on a 1.6 mm board, 0.2 mm drill is an **8:1** PTH aspect ratio at the upper edge of standard fab limits; `0.3 mm = 5.3:1` is safer unless microvia/advanced PTH is ordered)*. Never put thermal relief on thermal vias (§2.4).
  - Open thermal vias wick solder during reflow (creating voids/tilt). Preference order: true **via-in-pad (IPC-4761 Type VII / POFV: resin-filled + copper-capped)**; if budget prevents POFV, **top-side small mask tenting** (TI SLUA271 reports top-side tenting produces fewer random voids than bottom-side tenting; mask opening 0.1 mm larger than drill) plus windowed stencil paste. Leave the bottom side open for outgassing on tented vias, and confirm with X-ray on the first article.
  - **Small pads are the bigger risk:** One open `0.3 mm` via through a `1.6 mm` board holds `0.113 mm³`; a 0603 pad printed with a `0.12 mm` stencil leaves only about `0.05 mm³` of solder. Offsetting the via out of the pad costs nothing and beats every plugging option; a mask dot on a 0603 pad removes about 28% of its solderable area. Check the released files with **`scripts/gerber_audit.py open-vias`** (DRC never reports this) and re-check after any via cleanup, because "moved" counts from a script are not proof.
  - **Fabricator trap:** Low-cost "plugged" options do not always fill open pad holes with copper-capped resin; verify true POFV explicitly on the order screen.
- **Via current & resistance:** Calculate with `scripts/pcb_calc.py via`. A 0.3 mm drill, 18 µm plating via at `ΔT = 40 °C` carries ~1.3 A (6 vias on a 26 A MOSFET return is badly undersized). Cross-reference TI SLVA959B Table 3-1 (`ΔT = 10 °C`, 1 oz): 8 mil → 0.55 A, 10 mil → 0.81 A, 12 mil → 0.84 A, 16 mil → 1.1 A.
- **Parallel vias never share current equally:** The via nearest the current entry takes the most. Three parallel vias measured by field solution carried 59 / 26 / 15%, so `I / n` is optimistic. Size each via for the worst share (`scripts/copper_solver.py` prints it) or keep a `>= 2×` count margin.
- **Plane islands, necks & DC current density:**
  - Locate and connect (or remove) orphaned copper islands on `VBUS` / `+3V3` / `GND`.
  - Inspect plane necks where cutouts pinch copper: a 0.2 mm bridge reads "connected" in DRC while creating hot spots and high drop. Stop if calculated resistance disagrees with DRC!
  - **Trace resistance & narrowest bottleneck (`scripts/pcb_audit.py trace-drop`):** Measure exact copper length, narrowest segment, T-junction resistance, and voltage drop straight from `.kicad_pcb`. It models tracks only: if the path runs through a pour it returns `UNCHECKABLE`; then use **`scripts/copper_solver.py`** *(experimental)*.
  - **Total resistance hides short necks:** a `0.25 × 0.5 mm` neck adds about `1 mΩ` yet can overheat. Judge the locally averaged current density (`A/mm` per oz over `0.5 mm`) as well as the drop, and solve on two grids so the numerical error band is visible.
- **Thermal budget, `T_J / R_theta` & NTC placement:**
  - Compute `T_J = T_a + P_D (R_theta,JC + R_theta,CS + R_theta,SA)` with **`scripts/pcb_calc.py therm`** (derated target `T_J <= 0.8 · T_J,max`). **Also check the PCB laminate itself:** copper under pads should stay `<= T_g − 25 °C` (~105 °C on standard FR-4; a 175 °C MOSFET hits the FR-4 limit first!).
  - Analyze both continuous and transient peak loads.
  - **Remote NTC trap:** A sensor reading 94 °C can sit next to a 162 °C MOSFET. Place the NTC as close as possible to the hottest package body and estimate true junction temperature from measured current.

---

## 4. Phase 6 — Intentional Routing Order & Post-Route Physics

- **Routing order (never invert):**
  1. **Hot loops & power pours** (`C_IN → Q_HS → Q_LS → C_IN`, minimal area over solid L2 GND).
  2. **Gate-drive traces (TI SLVA959B):** Short, wide (**`>= 20 mil / 0.5 mm` at 1 oz**), ideally **vialess** on one layer; keep high-side gate and SW return tightly coupled as a parallel pair.
  3. **Kelvin current sensing:** Route a dedicated differential sense pair straight from the shunt pads. Mixing 24 mΩ of shared copper with a 20 mΩ shunt trips a 10.8 A limiter at 4.9 A! Verify with `scripts/pcb_calc.py kelvin`.
  4. **Clocks, differential pairs & controlled impedance:** Over solid GND; length-match intra-pair via `ΔL_max = t_skew,max / t_pd` (FR-4 microstrip `t_pd ≈ 5.8–6.5 ps/mm`, stripline `≈ 6.7–7.1 ps/mm`; run **`scripts/pcb_calc.py skew`**). Include **IC package flight-time (pin delay)** in high-speed memory/SerDes budgets; place symmetric **GND return vias** (within 1–2 mm) at every layer transition.
  5. **Low-speed signals:** Remaining nets.
- **Wide power buses on 2 layers:** Keep the wide power pour on one layer so the opposite layer remains open for crossings. Plan a dedicated GND via next to every SMD GND pad during placement.
- **Routing discipline:**
  - Run a fast pad-access / trapped-pin check before investing hours in routing.
  - Fix final conflicts by re-routing only a local window with fixed endpoints instead of ripping up the entire net.
  - **Routing-to-placement lock (`input.sha256`):** Bind accepted routing to SHA-256 digests of the placement/PCB file, netlist, design rules (`.kicad_dru`, etc.), and EDA version (`shasum -a 256` / `sha256sum -c input.sha256`). Matching net names allow stale routes to land silently on shifted footprints!
  - **Iterative improvement:** Never let a worse pass overwrite a better result; back up the first zero-unrouted solution immediately.
  - **Via cost and budget:** A cheap via cost (`1–2 mm` of track) lets an autorouter scatter vias over critical nets (22 on one emergency-stop net) while DRC stays clean. Price a via at `3–5 mm` of track, set a per-net budget (e.g., `<= 8` on safety, fault, and enable nets), and enforce it with `scripts/pcb_audit.py via-budget`.
  - **A power pour is not automatically a return plane:** a decoupled `+3V3` pour can carry return current; a raw battery bus or switch node injects its ripple instead. Keep clocks and sense lines off the layer next to it (`scripts/pcb_audit.py noisy-plane`).
  - **Gaps in the return plane:** Rows of via antipads merge into a slot, and a track crossing it forces the return current around. `scripts/pcb_audit.py return-path --nets "CLK|SCK|USB|PWM"` measures that detour next to solid ground planes (default limit `6 mm`; use `2–3 mm` for fast edges). It does not judge vias that change reference planes or layers without a ground plane beside them: check stitching vias there by eye. Fix gaps by moving vias or trimming the plane antipad only as far as the fab's drill-to-copper registration and the net's voltage allow.
  - **A re-route is a new layout:** Passing DRC says nothing about widths or lengths that were better before. Compare with the last accepted board (`scripts/pcb_audit.py layout-diff old.kicad_pcb new.kicad_pcb --nets "SW|GATE|SENSE"`), then repeat every physics check with the same rule files. On one finished board this exposed a regulator switch path that had shrunk from `0.50` to `0.18 mm` after DRC, a custom acceptance gate, and a second-model review had all passed. Two parallel tracks replacing one wide track are also reported; judge those by hand.
  - **Fix the rule, not each symptom:** When a scripted router broke one rule hundreds of times, moving vias one by one left about a quarter of them; adding the rule to the router and re-routing from the last conflict-free result cleared all of them. This applies to scripted routing, not to hand-tuned RF or analog layouts.
  - **Autorouters:** Restrict strictly to low-speed nets; lock critical nets, add keepouts over isolation and commutation zones, cap runtime/passes, and read **all warnings** in DRC afterward (`via_dangling`, `holes_co_located`, `hole_to_hole`, `starved_thermal`).
- **Post-route physics checks:**
  - **Noise:** Return-plane crossings and capacitive coupling from aggressors to victims.
  - **Coupling:** Loop inductance from actual copper geometry, ringing, and magnetic coupling into sensitive traces.
  - **Resonance:** Frequency, `Q`, and excitation source for each LC pair.
  - **Critical-net report:** Length, via count, intra-pair skew, and minimum clearance to the nearest noise aggressor.
