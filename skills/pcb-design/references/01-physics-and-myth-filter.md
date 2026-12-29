# 01 — Physics & Myth Filter

## Table of Contents
- [1. Eight Common Myths vs. Physics](#1-eight-common-myths-vs-physics)
- [2. Layer Stackups (2L, 4L, 6L) and Impedance Reference](#2-layer-stackups-2l-4l-6l-and-impedance-reference)
- [3. Ott EMC Radiated Emission Equations](#3-ott-emc-radiated-emission-equations)
- [4. High-Voltage & Safety Standards Hierarchy](#4-high-voltage--safety-standards-hierarchy)

---

## 1. Eight Common Myths vs. Physics

Many PCB guides repeat legacy rules of thumb blindly. When rules conflict, apply the physical principle below:

| # | Common Rule / Myth | Physical Reality (Primary Source) | Engineering Verdict |
|---|---|---|---|
| 1 | **Split AGND / DGND planes** | Henry Ott & ADI *Staying Well Grounded*: High-frequency return current follows the path of **lowest inductance** (directly under the trace), not lowest resistance. A single fast signal crossing a plane split forms a large dipole antenna. | **Default: one continuous GND plane + physical partitioning.** Both AGND and DGND pins of an ADC drop directly to the same solid plane. Split planes only for galvanic isolation (mains/medical/isolated rails) or proven µV DC common-impedance coupling; no signal may cross a split. *Vendor nuance:* TI SLVA959B §1.2 recommends a solid plane, while §1.3.1 asks for high-current motor return separation joining at one point. Resolution: keep the plane unbroken, partition high-current return loops geometrically, and star-tie quiet analog returns locally at the driver's AGND pin. Always verify the selected driver datasheet first. |
| 2 | **Use `SIG-GND-PWR-SIG` on 4 layers** | Rick Hartley & Eric Bogatin: On standard 1.6 mm stackups such as JLCPCB `JLC04161H-7628`, the thick core (~1.065 mm) sits **between L2 and L3**. L4 references L3 (PWR) across thin prepreg (0.21 mm), forcing return currents to jump to L2 GND through distant decoupling capacitors while weakening interplane capacitance. | **Default to `L1(SIG+PWR) / L2(GND) / L3(GND) / L4(SIG+PWR)`.** Every signal references a solid GND plane across thin prepreg (0.10–0.21 mm); place L2–L3 GND stitching vias within 1–2 mm of layer transitions. Move to 6 layers for dense multi-rail boards. *Acceptable trade-off:* if outer prepreg is thin and fast signals stay on L1, `SIG-GND-PWR-SIG` can work — document the return-path justification rather than flagging it blindly. |
| 3 | **3-decade decoupling (`1 µF + 0.1 µF + 0.01 µF`)** | Eric Bogatin, Rick Hartley & *The Art of Electronics 3* (§8.16.1 p.450): A holdover from through-hole packages. Identical SMT packages (0402/0603) share nearly identical ESL; mixing values creates **anti-resonance impedance peaks**. Small "10 µF" MLCCs can also lose most of their capacitance under 5 V DC bias. | **Use multiple identical-value capacitors** with low-inductance side-by-side via geometry (dual side vias / symmetric pad-side vias). Add lossy bulk capacitance (electrolytic/polymer) to damp supply-cable vs. ceramic resonances; verify effective MLCC capacitance on the DC-bias curve at operating voltage. |
| 4 | **Copper under inductors (always banned / always allowed)** | ADI **AN-139** (Christian Kueck), TI & Wurth Elektronik: Two distinct regions get conflated. **Under the hot loop (`C_IN → Q_HS → Q_LS → C_IN`):** a close solid GND plane cuts loop inductance by **>3×** vs. 2-layer and **14×** vs. 1-layer (187 → 13 nH in a 10×10 cm test loop at 27 MHz, 0.13 mm dielectric; your board ratio will vary). **Under the inductor / `dv/dt` SW node:** shielded metal-composite inductors (e.g., WE-MAPI/WE-HCI) have low eddy loss; unshielded ferrites suffer eddy loss that lowers `L` and adds heat. Copper reduces radiated EMI (RE) but can increase conducted EMI (CE) via parasitic capacitance. | Keep L2 **solid GND** under the hot loop. Do not flood L1 under the inductor or SW node; keep SW copper compact. Decide L2 copper cutout under the inductor from inductor shielding type and CE vs. RE priority using datasheet/bench tests. |
| 5 | **Fixed trace width from IPC-2221** | Douglas Brooks & Johannes Adam (**IPC-2152**): Legacy IPC-2221 assumes an isolated trace; an adjacent solid GND plane acts as a heat sink and runs traces significantly cooler. Real field failures happen at **copper necks** and **under-sized via counts**, not nominal trace widths. | Use IPC-2152 with a 1.5–2.5× safety margin. Scan copper paths for narrow necks. A 0.3 mm drill via with 18 µm plating at `ΔT = 40 °C` carries roughly **1.3 A** (conservative `k = 0.024`); use parallel vias for high current. *Nuance:* Brooks & Adam (Design007, 2022) argue connected traces dominate via temperature, so treat 1.3 A as a conservative margin-bearing design rule rather than a hard physical cliff. |
| 6 | **90° corners cause reflections and acid traps** | Howard Johnson & Eric Bogatin: A 90° bend on a 5 mil trace adds ~8.5 fF — invisible below ~20–40 GHz. Modern pressurized spray etching eliminated acid traps decades ago. | Use 45° or curved bends for density, shorter runs, clean workmanship, and HV field grading; a 90° corner on 50 MHz SPI is harmless. Focus effort on return paths and loop area. (TI SLVA959B §4 still discourages 90° bends; since 45° costs nothing, using 45° avoids pointless friction.) |
| 7 | **`3W` crosstalk rule** | Eric Bogatin: Field fringing and neighbor coupling are governed by height `H` above the reference plane (**`3H` rule**), not trace width `W`. | Moving the reference plane closer (4-layer thin prepreg) beats widening trace spacing on a 1.6 mm 2-layer board by a large margin. |
| 8 | **"`ERC/DRC = 0`" means a good board** | Hardware post-mortems across real boards show DRC misses swapped TX/RX, mirrored footprints, silicon errata, TVS clamp overshoot, shared shunt return paths, plane necks, and buggy custom check scripts. | DRC is only the first filter. Require netlist intent assertions, proximity/current/thermal audits, SPICE, and tool validation. |

---

## 2. Layer Stackups (2L, 4L, 6L) and Impedance Reference

- **Fundamental rule:** Every signal and power trace needs an uninterrupted reference plane on an adjacent layer. Two signal layers should not share a single reference plane without explicit crosstalk analysis.
- **2-layer (low-speed / simple):** Bottom layer is a nearly unbroken GND plane; top holds parts, signals, and power traces. Keep bottom-layer jumpers to a few millimeters and never underneath high-speed signals. Thinner laminate (0.8 mm) halves loop height.
- **4-layer — Default A:** `L1 (SIG+PWR) / L2 (GND) / L3 (GND) / L4 (SIG+PWR)`. Lowest EMI and cleanest return paths.
- **4-layer — Alternative C (high shielding):** `L1 (GND) / L2 (SIG+PWR) / L3 (SIG+PWR) / L4 (GND)`.
- **4-layer — Avoid:** `S / S / GND / S` (two signal layers share one plane) and thick-core `S / GND / PWR / S` unless justified.
- **6-layer recommended:** `S / G / S / G / S / G` (power routed/poured on signal layers) or standard `S / G / S / P / G / S`. Avoid `S / P / S / S / G / S`.
- **Example JLCPCB 4-layer 1.6 mm 50 Ω microstrip widths:**
  - `JLC04161H-7628` (0.21 mm prepreg, 1.065 mm core, `D_k ≈ 4.4`): **0.35–0.37 mm**
  - `2116` prepreg (0.116 mm): **~0.20 mm**
  - `3313` prepreg (0.099 mm): **~0.17 mm**
  - 2-layer 1.6 mm microstrip: ~2.8 mm (impractical); coplanar waveguide over GND (0.15 mm gap): ~1.0 mm; 0.20 mm gap: ~1.2 mm.

---

## 3. Ott EMC Radiated Emission Equations

Source: Henry Ott, *Electromagnetic Compatibility Engineering* (Ch. 6); Clayton Paul, *Introduction to EMC* (Ch. 10). Compute with `scripts/pcb_calc.py emc`.

- **Differential-mode loop radiation (including test-site ground reflection):**
  $$E_{DM} = \frac{2.632 \times 10^{-14} \cdot f^2 \cdot A \cdot I}{r} \quad [\text{V/m}]$$
  - Loop area `A` × 2 → **+6 dB** emission.
  - Frequency `f` × 2 → **+12 dB** emission (`f²` scaling).
  - Current `I` × 2 → **+6 dB** emission.
- **Common-mode cable radiation (dominant source on cabled products):**
  $$E_{CM} = \frac{1.257 \times 10^{-6} \cdot f \cdot L \cdot I_{CM}}{r} \quad [\text{V/m}]$$
  - Just **5 µA** of common-mode current on a **1 m** cable at **100 MHz** produces ~46.4 dBµV/m at 3 m, exceeding the FCC Class B limit (43.5 dBµV/m).
- **Units (SI):** `f` [Hz], `A` [m²] (CLI input: `cm²` → `10⁻⁴ m²`), `I` and `I_CM` [A], `L` [m], `r` [m].
- **Switching waveform envelope:** Trapezoidal wave is flat to `f₁ = 1/(πτ)`, falls −20 dB/decade to `f₂ = 1/(π t_r)`, and falls −40 dB/decade above `f₂`.

---

## 4. High-Voltage & Safety Standards Hierarchy

- **IPC-2221B** is a baseline design guideline only; it does not grant regulatory safety approval on its own.
- **AoE 5 V/mil** (`≈ 0.197 kV/mm ≈ 5.08 mm/kV`, roughly **5.1 mm/kV**, 1989) is only a coarse rule of thumb; **never use it in place of safety creepage/clearance standards** (at `1 kV`, it corresponds to **`~5.1 mm`**, not `~0.2 mm`!).
- **Order-of-magnitude dielectric breakdown strengths:** air ~3 kV/mm, FR-4 ~20 kV/mm, solder mask >20 kV/mm, Kapton ~300 kV/mm. Solder mask and coatings are **not** mechanical or safety insulation.
- **Commercial and motor-drive standards:** **IEC 62368-1** for IT/AV/consumer electronics; **IEC 61800-5-1** for adjustable-speed power drives. Pollution degree (typical PD2 enclosed, PD3 industrial/motor), material group (CTI), working altitude, and repetitive PWM peak voltage directly govern **clearance** and **creepage**.
