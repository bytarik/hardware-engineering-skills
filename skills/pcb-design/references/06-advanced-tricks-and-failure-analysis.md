# 06 — Advanced Tricks, Reliability Physics & Bench Failure Analysis

## Table of Contents
- [1. Power Stability & Filter Pitfalls](#1-power-stability--filter-pitfalls)
- [2. Half-Bridge, Miller Protection & RC Snubbers](#2-half-bridge-miller-protection--rc-snubbers)
- [3. Crystal Oscillator Margin (ST AN2867)](#3-crystal-oscillator-margin-st-an2867)
- [4. Precision Analog (Pease/Brokaw) & RF / Antenna](#4-precision-analog-peasebrokaw--rf--antenna)
- [5. High-Speed SI, Via Stubs, Fiber Weave & Lifetime Physics](#5-high-speed-si-via-stubs-fiber-weave--lifetime-physics)
- [6. DFM/DFT, Mains Spacing & Bench Symptom-to-Cause Table](#6-dfmdft-mains-spacing--bench-symptom-to-cause-table)

---

## 1. Power Stability & Filter Pitfalls

- **Ferrite bead + MLCC anti-resonance (ADI AN-1368, Murata):** Below resonance a ferrite looks inductive and forms an LC tank with low-ESR ceramics, **amplifying noise by +10–15 dB** instead of attenuating it.
  - **DC-bias saturation:** As load current approaches rated current, core saturation collapses impedance and can erase `>= 15 dB` of attenuation. Run at **`<= 20–30%`** of rated DC current for predictable filtering.
  - **Damping:** Add a parallel **`R_d`–`C_d`** damper near the load, a small series resistor (5–10 Ω only on `< 20 mA` analog/PLL rails), or a lossy bulk cap (electrolytic/polymer). Model with `scripts/pcb_calc.py filter`.
  - **Layout:** Never route noisy digital traces under or alongside a ferrite bead (parasitic capacitance bypasses it).
- **SMPS input LC filter — Middlebrook stability criterion:** A regulated SMPS presents **negative incremental input resistance** (`Z_in = −V_in² / P_in`). If `|Z_out,filter| >= |Z_in,SMPS|`, the input filter oscillates.
  - **Practical fix:** Place a parallel `R_d`–`C_d` damper across `C_f` with **`C_d ≈ 4 × C_f`** and `R_d ≈ √(L_f / C_f)` (`scripts/pcb_calc.py filter --vin ... --pin-w ...`; buck sizing: `scripts/pcb_calc.py buck`).
- **Legacy LDO ESR stability tunnel:** Older PNP/NPN LDOs (e.g., LM1117 family) require output-cap ESR within a specific stability window. Never swap tantalum for ultra-low-ESR ceramic without verifying the datasheet ESR-vs-load plot.
- **Power sequencing & CMOS latch-up:** When an I/O rail rises before the core rail on multi-rail MCUs/FPGAs/DDR, ESD diodes can trigger back-powering or latch-up. Verify ramp-up/down ordering and add **bleeder resistors** for rapid power-cycle recovery.

---

## 2. Half-Bridge, Miller Protection & RC Snubbers

- **Parasitic Miller turn-on (TI SLUA618, Infineon CoolSiC):** When the complementary switch turns on, high `dv/dt` injects current through the off-switch's `C_gd`:
  $$I_{Miller} = C_{gd} \cdot \frac{dv}{dt}, \qquad V_{gs,pk} \approx \min\!\left(V_{bus}\cdot\frac{C_{gd}}{C_{gd}+C_{gs}},\; I_{Miller}\cdot R_{g,top}\right) + L_S\frac{di}{dt} < V_{th,min}(T_{j,max})$$
  - The capacitive divider is driven by **bus swing `V_bus`**, not the gate-driver supply! `R_g,top` = internal gate resistance + external `R_g,off` + driver pull-down resistance. Because `C_gd` is voltage-dependent, verify final waveforms in simulation.
  - **Mitigation:** Split `R_g,on` and low `R_g,off` (anti-parallel Schottky), add an active Miller clamp where needed, and favor **4-pin Kelvin-source packages** (TO-247-4, TOLL, D2PAK-7) to keep `L_S · di/dt` out of the gate loop. Remember `V_th` drops at `T_j,max`; confirm via **double-pulse testing**.
- **Linear-mode SOA & short-circuit DESAT:** Size precharge/hot-swap FETs against **linear-mode SOA + pulse power + thermal instability (Spirito effect)**, not continuous `I_D`. Keep **DESAT + comparator propagation delay (µs budget)** below the switch's short-circuit withstand time; validate in Phase 10 `6b`.
- **Regenerative motor energy:** Kinetic energy rarely fits in bus capacitors. Example: a 30 kg vehicle at 3 m/s holds `½ m v² = 135 J`; a 2 mF bus ramping 25 → 60 V absorbs only `~3 J`. Always calculate braking with the battery disconnected or full — size a brake chopper/resistor for that energy (TVS diodes alone cannot absorb it), and keep MOSFET `V_DS` above clamp peak.
- **Dead-time & hardware-only shutdown:** Hardware dead-time prevents shoot-through; short-circuit trip must turn off the gate **even if the MCU hangs** (direct comparator/driver path).
- **Bootstrap diode (`t_rr` trap):** A slow-recovery diode dumps `C_boot` back into `V_CC` on turn-on, spiking the rail and overheating. Negative SW-node spikes during turn-off are a separate loop-inductance event that can overcharge `C_boot`; control them with compact loops, tuned `R_g,off`, and series `R_boot` (2–10 Ω). Use ultra-fast, low-`Q_rr` diodes, and remember bootstrap caps do not refresh at 100% duty cycle.
- **Parallel MOSFETs:** Never share one gate resistor; place a **dedicated gate resistor** immediately at each gate pin to suppress 50–200 MHz VHF parasitic oscillation.
- **Empirical RC snubber (`f₀ / 2` method):**
  1. Measure undamped SW-node ringing frequency `f₀` with a short GND-spring scope probe.
  2. Parallel a trial `C_test` that drops ringing to approximately **`f₀ / 2`**.
  3. Run `scripts/pcb_calc.py snubber`: `C_p = C_test / 3`, `L_p = 1 / ((2π f₀)² C_p)`, `R_snub = √(L_p / C_p)`, `C_snub = 3–4 C_p`, resistor loss `P = C_snub V_bus² f_sw` (use pulse-rated resistor with `>= 2×` power margin).
- **Modeling limit:** Linear `R_total >= 2√(L/C)` is only a pre-screen. Confirm nonlinear capacitances and driver impedance in `ngspice` or double-pulse tests; avoid double-counting `E_oss` and recovery energy.

---

## 3. Crystal Oscillator Margin (ST AN2867)

- **Load capacitors:** `C_L1 = C_L2 = 2(C_L − C_s)` (typical stray `C_s ≈ 2–5 pF`). Omitting `C_s` causes permanent frequency error.
- **Negative resistance / gain margin (`GM = g_m / g_m,crit`):** Bench startup does not guarantee production startup across cold/aged crystals:
  $$g_{m,crit} = 4 \cdot ESR \cdot (2\pi f)^2 \cdot (C_0 + C_L)^2$$
  - Require **`GM >= 5×`** for both HSE and LSE (AN2867 §3.4; `scripts/pcb_calc.py crystal`).
- **Drive level (`DL`) & layout:** Add series `R_ext` on `OSC_OUT` if `DL` exceeds rating. Measure `V_pp` across `C_L1` and pass `--cprobe-pf 1.0 --dl-max-uw ...` to `scripts/pcb_calc.py crystal` (uses conservative effective tip capacitance `2 C_L + C_probe`). Route crystal, load caps, and MCU pins as short as possible, surround with a `VSS` guard ring, place a quiet local GND island directly beneath, and keep PWM/SPI/clocks/noisy return currents out from under it.

---

## 4. Precision Analog (Pease/Brokaw) & RF / Antenna

- **Driven guard rings:** Around high-impedance nodes (pA, photodiode, pH, EMG), drive the guard ring to the **same potential** (buffered), not to GND.
  - **Counter-intuitive rule:** **Open the solder mask** over the guard ring and gap — mask absorbs moisture and ionic flux residue, creating surface leakage. Use ENIG and wash thoroughly.
- **Seebeck thermal EMF:** Copper–solder and copper–Kovar junctions generate **1–40 µV/°C**. Place sensitive differential pairs thermally symmetrically, away from hot regulators, power resistors, and fan airflow.
- **Microphonic / piezo MLCCs:** Class 2 ceramics (X7R/X5R) generate voltage under vibration. Use **C0G/NP0** in precision analog filters, audio/EMG front-ends, and PLL loops.
- **RF & module antennas:**
  - Extend the antenna past the board edge or keep **all layers copper-free** around/under it, plus **~15 mm metal clearance** inside the enclosure (no battery, display, screw, or shield).
  - The GND plane is the other half of the antenna (at least `λ/4 ≈ 31 mm` at 2.4 GHz).
  - Plastic enclosures detune antennas **100–200 MHz low**: include a 3-pad **Pi/T matching network** (0 Ω series fitted, shunts DNP) and tune with a VNA inside the final enclosure.
  - Size Wi-Fi supply rails `>= 500 mA` (~350 mA peaks) with `10 µF + 0.1 µF` at the pin; ripple `< 80 mVpp` (802.11n) / `< 120 mVpp` (802.11b).

---

## 5. High-Speed SI, Via Stubs, Fiber Weave & Lifetime Physics

- **Rise time, not clock rate:** `BW ≈ 0.35 / t_r` (1 ns edge → 350 MHz; 5 ns → 70 MHz). Pick the slowest GPIO slew/drive setting that meets timing, and leave series-termination footprints on fast outputs.
- **Via stub quarter-wave resonance:** Unused via barrels cut deep notches in `S_DD21`:
  $$f_{res} = \frac{c}{4 \cdot L_{stub} \cdot \sqrt{D_{k,eff}}}$$
  Check 5/10/25 Gbps NRZ limits with `scripts/pcb_calc.py stub`; use back-drilling or bottom-layer transitions if exceeded.
- **Fiber weave skew (`> 3 Gbps`):** Prefer flat-glass weaves (**3313 / 1067 / 2116**) over loose **1080**, or route differential pairs at 10–15° relative to the weave.
- **Differential coupling & antipads:** Tight coupling (`S = W`) is sensitive to etch tolerance; loose coupling (`S = 2W–3W`) tracks single-ended 50 Ω easily but relies on an unbroken reference plane. Compensate intra-pair skew **where it originates** (`scripts/pcb_calc.py skew`; PDN target impedance: `scripts/pcb_calc.py pdn`). Relieve capacitive dips under wide connector pads with local antipads without creating merged plane slots.
- **Real junction temperature (`Ψ_JT` vs. `R_theta,JA`):** JEDEC 2s2p `R_theta,JA` rarely matches custom PCBs. Estimate real junction temperature from measured case-top temperature via **`T_J = T_T + Ψ_JT · P_D`** (`scripts/pcb_calc.py reliability`; full `R_theta` stack: `scripts/pcb_calc.py therm`).
- **Arrhenius 10 °C law:** Every **+10 °C** roughly **halves** electrolytic capacitor life: `L_H = L₀ · 2^((T₀ − T_op)/10)` (`scripts/pcb_calc.py reliability`).
- **MLCC flex-crack:** Use **soft-termination** MLCCs for packages `> 1206`, near screws/connectors, or under vibration — ordinary flex cracks short and ignite.

---

## 6. DFM/DFT, Mains Spacing & Bench Symptom-to-Cause Table

- **Copper balance & warpage (`IPC-2221B §5.2.4/6.3` mandates symmetry; numeric percentages are fab/drawing targets):** Common target is **40–60%** copper per layer with **<= 15–20%** delta between mirrored pairs *(varies with class and resin fill)*. Add copper thieving on sparse layers at `>= 3W` from active traces with no floating islands.
- **0.4 mm fine-pitch & paste (`IPC-7351` land patterns, `IPC-7525` stencil design):** Solder mask dam **`>= 0.08–0.10 mm`** (wider on white/black/matte masks); NSMD pads, 10–15% stencil aperture reduction, and windowed exposed-pad paste.
- **DFT / ICT pogo test pads:** Prefer single-side (bottom), 0.050" / 0.100" grid, **`>= 0.9 mm`** pad, **`>= 1.77 mm`** center pitch, **`>= 5 mm`** from tall parts, no mask, no paste.
- **230 V Mains / ES1 (IEC 62368-1 & IPC-2221B):** ES1 is **`<= 30 Vrms / 42.4 Vpk / 60 Vdc`** *(plus current, `> 1 kHz` frequency, and energy/capacitance limits)*. Practical bare FR-4 reinforced target for 230 V mains ↔ SELV: **`>= 6 mm`** before rectification (`<= 250 Vrms`, PD2, `<= 2000 m`), **`>= 8 mm`** for rectified DC bus/PFC (325–400 V) or PD3 (standard minima: clearance 3.0–3.8 mm; creepage **5.0 mm** for **250 V PD2 CTI IIIa/IIIb**; verify via `scripts/pcb_calc.py creepage`). **IPC-2221B Table 6-1 uses peak AC/DC voltage:** 230 Vrms = **325 Vpk** → `B2` (uncoated external, `<= 3050 m`) 301–500 V row is **2.5 mm** (`1.25 mm` covers only 151–300 V!), and `B3` (`> 3050 m`) is **12.5 mm** (lower rows: `<= 30 V` **0.1 mm** | `31–150 V` **0.6 mm** metric). **A slot extends creepage only when `>= 1.0 mm` (PD2) or `>= 1.5 mm` (PD3), and never increases clearance (through air).**
- **Standard vs. Economy PCBA tiers (typical fab rules):**
  - *Economy:* 0402, `>= 0.4 mm` IC pitch, `>= 0.5 mm` BGA, 2/4/6 layers, 0.8–1.6 mm, single-sided, small batches.
  - *Standard:* 01005, `>= 0.35 mm` IC pitch, `>= 0.3 mm` BGA, `>= 70×70 mm` panel + 5 mm rails + 2 mm tooling holes + 1 mm mask-open fiducials, double-sided.
  - Changing solder mask color on 4-layer boards can bump service tier; extended parts carry per-reel feeder fees; confirm polarity in the fab's placement preview rather than relying on pin numbers.

### Bench Symptom → First Suspect (12 Classic Cases)

| Symptom | First Suspect |
|---|---|
| Boots intermittently or only on fast power cycles | Floating strap pin (e.g., ESP32 GPIO0), slow rail ramp vs. EN RC, brownout |
| Resets under Wi-Fi / motor load | Weak regulator / LDO headroom drop, cable IR drop, missing bulk cap |
| Programmer cannot see MCU | Swapped SWDIO/SWCLK, NRST held low, missing VTref, boot pin, clock too fast (**try 100 kHz**) |
| USB device not enumerated | `27 kΩ` instead of `27 Ω`, swapped D+/D−, wrong ESD array pinout, crystal not oscillating |
| No `VBUS` from USB-C PD charger | Missing or shared single 5.1 kΩ resistor across `CC1`/`CC2` |
| Regulator output equals input | Fixed vs. adjustable part mix-up, or missing feedback divider |
| Power rail shorted | Reversed regulator/diode/tantalum, wrong ESD footprint (`VBUS→GND`), solder bridge |
| Excess current / hot board | Bridges on tight passives, rotated IC, reversed polarity |
| Works on bench, dead in machine | Bench USB was back-powering logic; main power path is open |
| LED dims when motor starts | Shared wire/connector IR drop; measure voltage directly at board terminals |
| UART completely silent | Swapped TX/RX, wrong crystal causing baud mismatch, strap disabling boot log |
| LED glows faintly when powered off | Back-powering via ESD diode from an idle-high external signal |
