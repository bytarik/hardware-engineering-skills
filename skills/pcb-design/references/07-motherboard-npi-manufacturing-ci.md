# 07 — Motherboard NPI, Manufacturing QA & Hardware CI/CD

## Table of Contents
- [1. Industrial NPI Lifecycle (EVT → DVT → PVT → MP)](#1-industrial-npi-lifecycle-evt--dvt--pvt--mp)
- [2. Fabrication Data Package & Bare-Board QA](#2-fabrication-data-package--bare-board-qa)
- [3. BGA Fanout, HDI & High-Speed / PDN Architecture](#3-bga-fanout-hdi--high-speed--pdn-architecture)
- [4. Surface Finish, Laminate & Moisture Reliability](#4-surface-finish-laminate--moisture-reliability)
- [5. SMT Factory Inspection Line (PCBA QA)](#5-smt-factory-inspection-line-pcba-qa)
- [6. Hardware CI/CD, System SI/PI, Platform Security & DFMEA](#6-hardware-cicd-system-sipi-platform-security--dfmea)

---

## 1. Industrial NPI Lifecycle (EVT → DVT → PVT → MP)

Production motherboards and industrial control boards do not jump from one prototype straight to volume; each phase has a defined exit gate:

| Stage | Focus & Metrics | Required Exit Evidence |
|---|---|---|
| **EVT** *(Engineering Validation)* | Initial functional bring-up: rails, sequencing, clocks, comms, coarse thermals, bodge-wire list. | Schematic/PCB defect log, power-ramp scope captures, revision delta. |
| **DVT** *(Design Validation)* | Design margins in final enclosure & parts: **HALT**, **`IEC 60068-2-x`** vibration/shock/drop, **`IPC-9701`** thermal cycling, **IST/CAF** & high-impedance **SIR/ionic cleanliness**, BGA/MLCC fatigue (Coffin-Manson), warpage; full **EMC/EMI** (CISPR 32 / FCC) + **IEC 61000-4-2/4/5/6** immunity. | Environmental/EMC reports, WCA tolerance closure, SI/PI measurements, mechanical fit sign-off. |
| **PVT** *(Production Validation)* | Pilot run on the production line (e.g., 50–200 units): **FAI** (*First Article Inspection*), first-pass yield (**FPY**), reflow profile lock, **HASS** screening, FCT cycle-time optimization. | FAI report, SPI/AOI/AXI Pareto, test-time and FPY report. |
| **MP** *(Mass Production)* | Ongoing production & supply control: **ECN/ECO** (engineering change orders), **PCN** (part change notice tracking), **AVL** (*Approved Vendor List* — dual-source critical parts). | Locked revision manifest, AVL table, lot barcode traceability. |

---

## 2. Fabrication Data Package & Bare-Board QA

- **Intelligent fab package (preferred):** **ODB++** or **IPC-2581** bundles copper, drills, stackup, dielectric constants, impedance targets, and netlist in one container — eliminating layer-order and naming mistakes common with Gerber.
- **If using Gerber RS-274X / X2:** Always include an **`IPC-D-356A`** netlist so the fab's 100% electrical test (*Flying Probe* / *Bed-of-Nails*) checks copper against design intent rather than merely testing a Gerber against itself.
- **Panel coupons:** On impedance-controlled boards, add **TDR impedance coupons** (50 Ω SE, 85/90/100 Ω diff) and **destructive microsection coupons** on the panel rail; verify plating thickness, dielectric thicknesses, and annular ring in the lot report.
- **IPC-6012 Class 2 vs. Class 3:**

| Property | Class 2 *(Commercial / Industrial)* | Class 3 *(High-Reliability / Critical)* |
|---|---|---|
| **PTH copper plating** | Average **`>= 20 µm`** (min ~18 µm) | Average **`>= 25 µm`**, **minimum `>= 20 µm`** |
| **Outer annular ring (AR)** | Up to 90° breakout allowed | **`>= 50 µm`** (2 mil), **zero breakout** |
| **Inner annular ring (AR)** | Up to 90° breakout allowed | **`>= 25 µm`** (1 mil), **zero breakout** |
| **Typical use** | Commercial, consumer, industrial | Medical, automotive, aerospace, continuous safety/power |

---

## 3. BGA Fanout, HDI & High-Speed / PDN Architecture

- **BGA fanout rules:**
  - **`>= 0.8 mm` pitch:** Standard dog-bone fanout (via beside pad).
  - **`<= 0.5 mm` pitch:** **IPC-4761 Type VII** (*filled & capped via-in-pad*, conductive or non-conductive resin fill + planarized copper cap / POFV to prevent solder wicking and voids).
  - **Pad/mask:** Prefer **NSMD** (*Non-Solder Mask Defined*) pads on fine-pitch BGAs for better fatigue life and copper anchoring.
  - **Decoupling & power:** Drop power/GND balls straight through short vias to backside decoupling; size high-current via arrays with `scripts/pcb_calc.py via`.
- **HDI microvia rules:**
  - `IPC-T-50M / IPC-6012` laser microvia limit is **AR `<= 1:1`** (depth `<= 0.25 mm`); target **0.7–0.8:1** for manufacturability.
  - **Staggered vs. stacked:** Only use stacked microvias when **copper-filled**, **`<= 2` levels**, and **never directly atop a buried via**; stagger level 3+ (high-AR stacked microvias face known thermal-cycle opening risk per IPC 2019 guidance).
- **PDN target impedance & Remote Sense:**
  $$Z_{target} = \frac{V_{dd} \cdot (\text{Ripple}\% / 100)}{I_{transient}}$$
  Compute `Z_target` and max allowable `L_PDN = Z_target / (2π f_max)` using **`scripts/pcb_calc.py pdn`**. On high-current CPU/SoC/FPGA VRMs, route feedback as a quiet differential **`V_sen+ / V_sen−` (*Remote Sense*)** pair straight from the load pins (compensating copper IR drop — never sense at the output capacitor bank).
- **DDR4 / DDR5 & PCIe:**
  - **DDR4:** Fly-by topology for command/address/clock. **DDR5:** Two independent 32-bit sub-channels (+ ECC) with on-DIMM/board **PMIC**.
  - **Package flight-time (pin delay):** Include die-to-ball package delays inside length-matching budgets on high-speed memory and SerDes nets.
  - **PCIe (Gen1/2 = `100 Ω`, Gen3+ = `85 Ω` diff; typical board target ±10%):** Use controlled reference cutouts under AC-coupling cap pads per TI SNLA426 (depth is geometry-dependent, 0–2 layers, validated by field solver/TDR); keep reference **continuous outside the cutout** so return current skirts around it. Place GND stitching vias/caps at layer transitions (stitching vias do not "repair" a cutout inside a single plane).

---

## 4. Surface Finish, Laminate & Moisture Reliability

- **Surface finish selection:**
  - **ENIG:** Flat and great for fine-pitch BGA/QFN, but poorly controlled immersion-gold baths can hyper-corrode electroless Ni-P (**Black Pad**), causing brittle joint fractures.
  - **ENEPIG:** Adds a **palladium (Pd)** barrier between Ni and Au, **sharply reducing Black Pad risk** (though still sensitive to bath control) and enabling wire bonding.
  - **OSP:** Very flat and inexpensive; short shelf life, sensitive to multiple reflows and long storage.
  - **HASL:** Poor coplanarity; **unsuitable** for fine-pitch QFN/BGA (acceptable only for coarse THT/SMD prototypes).
- **Laminate selection:**
  - Use **High-Tg (`>= 170 °C`)** FR-4 on thick multi-layer lead-free boards (245–260 °C reflow) to limit Z-axis expansion and via barrel cracking.
  - Select **CAF-resistant** (*Conductive Anodic Filament*) laminates in high-voltage or humid environments to prevent dendrite shorts along glass fibers.
- **MSL & moisture control (`IPC/JEDEC J-STD-020` classification, `J-STD-033` handling/baking):**
  - Exceeding floor life on MSL 2a–5a parts causes steam-driven **popcorning** in reflow. Track humidity indicator cards/desiccants on the line and add **`J-STD-033`** baking profiles when exposed.

---

## 5. SMT Factory Inspection Line (PCBA QA)

Catch defects at the **cheapest stage** along the SMT line:

1. **3D SPI (*Solder Paste Inspection*):** Paste volume, area, height, and bridging risk (literature attributes roughly 50–70% of SMT defects to printing).
2. **3D AOI (*Automated Optical Inspection*):** Presence, shift, polarity, tombstoning, and visible fillets.
3. **AXI (*Automated X-Ray Inspection*):** Hidden joints (BGA, QFN exposed pad, LGA). **`IPC-A-610J (2024) §1.1`** no longer publishes X-ray accept/reject criteria; normative BGA void rules live in **`J-STD-001J §7.5.14.1`** (collapsing) / **`§7.5.14.2`** (non-collapsing) plus **Annex C** X-ray guidelines; **`IPC-7095E`** is a guidance document *(history: E 25% → F 30% → G/H ball-type dependent)*.
4. **JTAG IEEE 1149.1 *Boundary Scan*:** Open/short testing on inaccessible fine-pitch BGA pins.
5. **ICT (*In-Circuit Test*):** Bed-of-nails checks for passive values, polarity, opens/shorts, and rail resistances.
6. **FCT (*Functional Test*) + Barcode Traceability:** Real firmware/load validation linking serial numbers to lot, reflow profile, and operator.
7. **Production-Line Safety Test *(mains / industrial)*:** Run a **brief routine Hi-Pot (1–4 s)** on every unit — never repeat the 60 s Phase 10 `1c` type test on 100% of production (stresses insulation). Use DC equivalent if Y-caps remain fitted; isolate MOV/TVS devices or test before populating them. Run **PE continuity** on every Class I (earthed) final unit ensuring conductor sizing handles test current.

---

## 6. Hardware CI/CD, System SI/PI, Platform Security & DFMEA

- **Git-based hardware CI/CD:** Run **KiBot** on every pull request (ERC, `--schematic-parity` DRC, Gerber/BOM/CPL, schematic PDF) and visual **`kidiff`** diffs for human review.
- **System-level SI/PI validation (DVT/PVT):** Insertion-loss budget (`dB/in` + connectors + cables), **TDR/TDT**, eye / **COM**, PCIe **REFCLK 100 MHz HCSL jitter/SSC**, lane polarity/reversal, `PERST#/PRSNT#/WAKE#`, VRM load-step/load-line and measured PDN impedance; DDR4 `VrefCA/VTT/ODT`; DDR5 PMIC rails, on-die ODT and internal Vref (no external `VTT`), training/margin, memtest, and PCIe stress.
- **Platform bring-up & firmware security gate:** SPI flash / BIOS / UEFI / EC boot chain, S3–S5 power states, RTC/coin cell, **Secure Boot / signed firmware / anti-rollback**, production debug/JTAG lock, **SBOM**, and **CVE** tracking.
- **SPICE Monte Carlo & WCA (*Worst-Case Analysis*):** Run both statistical Monte Carlo and corner WCA across component tolerances and temperature drift on critical analog, feedback, protection, and filter blocks.
- **DFMEA (`AIAG-VDA 2019` / `SAE J1739:2021`):** Score failure modes with **Action Priority (`AP: H / M / L`, `S/O/D` table)** — legacy **`RPN = S × O × D`** is no longer the primary decision metric. Link high-`AP` items directly to `design/intent.json`, single-fault tests, and bench bring-up checks.
- **Connected-device / IoT factory provisioning & field security:**
  - **Unique per-device identity:** Flash unique NVS credentials per board (`web`, `setup`, `remote/MQTT`, `api`); strip ambiguous characters (`l, i, o, 0, 1`) from human-readable passwords, restrict file permissions (`0600`), and reject duplicate MAC provisioning.
  - **Signed immutable OTA:** RSA-3072/ECDSA signed updates, embedded version-string verification, write-once release artifacts, and `safe_mode` / A/B rollback.
  - **Hardened BLE & remote access:** Require physical button confirmation for BLE provisioning (ban `authorizer: none`); never gate life-safety actions on cloud/AI; recover safely after power loss; enforce server-side rate/size/alert limits.
  - **Concurrent RAM/heap budget:** Measure free heap under simultaneous Wi-Fi + BLE + dual TLS; release MQTT/TLS buffers during OTA.
