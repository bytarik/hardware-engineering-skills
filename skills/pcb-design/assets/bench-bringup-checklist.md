# Bench First-Power Bring-Up Checklist (`design/gates/phase-10-bench.md`)

> Keep all evidence and capture file paths relative to the project root. Do not leave non-applicable rows blank — mark `NA` with a brief reason.

- **Project / Board:** `<board-name>`
- **Revision:** `<0.1>`
- **Serial / Unit:** `<SN-001>`
- **Operator / Date:** `<name / YYYY-MM-DD>`

| Step | Test Point / Scope | Instrument / Probe | Pass Limit | Measured | Date / Duration | Verdict (`PASS`/`FAIL`/`NA`) |
|---|---|---|---|---|---|---|
| **1a** | All power rails -> GND (unpowered short check) | DMM (low-voltage continuity / resistance) | No short circuit | `<reading>` | `<YYYY-MM-DD>` | `<...>` |
| **1b** | Each barrier separately: primary <-> secondary, power stage <-> chassis/heatsink *(bridge nets on same side together; remove TVS/MOV spanning barrier; account for Y-caps & bleeder R)* | Insulation tester (`<=50 V`: 250 V, `50–500 V`: 500 V, `>500 V`: 1000 VDC; `<5 mA`) | **`> 10 MΩ`** (60 s) | `<reading>` | `<60 s>` | `<...>` |
| **1c** | Mains / industrial safety type tests *(`NA` for barrierless SELV)* | AC Hi-Pot tester, 25 A PE bond tester, leakage meter, calipers | **Disconnect MOV/TVS/GDT first and bridge nets on the same side.** 1.5–3 kV AC / 60 s per class (or DC eq. `sqrt(2)*AC` if Y-caps fitted); PE `< 0.1 Ω @ 25 A` (Class I); HV partial discharge. Bare-board creepage pre-assembly; touch leakage after Step 2 | `<reading>` | `<60 s>` | `<...>` |
| **2a** | Reverse-polarity / precharge & current-limited power rails (USB/aux first, then main rail) | Bench PSU (e.g. 0.2 A current limit) + DMM | Within ±2–3%; external 5 V `< 0.1 V` when off | `<reading>` | `<...>` | `<...>` |
| **2b** | Multi-rail power sequencing, monotonicity, `PGOOD`, and `nRESET` timing | Oscilloscope (single-shot capture) | Matches datasheet sequence; no dip/rollback | `<reading>` | `<...>` | `<...>` |
| **3** | Isolated rails & comms (CAN / RS-485 / UART simultaneous traffic) | DMM + logic analyzer / adapter | Isolated 5 V inside band; zero frame errors | `<reading>` | `<...>` | `<...>` |
| **4** | Emergency-stop / safety channels (each channel **alone**, other forced inactive) | Oscilloscope + controlled load | Trips independently inside target time (e.g. 0.3–0.8 s) | `<reading>` | `<...>` | `<...>` |
| **5** | Main switch turn-off (`V_GS`, `V_BUS-GND`) | `V_BUS-GND`: short GND-spring probe. **High-side `V_GS`: differential / isolated probe ONLY** | Within target turn-off time & peak V limit | `<reading>` | `<...>` | `<...>` |
| **6** | Full-load phase peak / snubber verification (`V_DS` low-side FET) | Oscilloscope (**short GND-spring probe**) | Below absolute rating (add snubber if exceeded) | `<reading>` | `<...>` | `<...>` |
| **6b** | Double-pulse, DESAT short-circuit trip time & precharge/hot-swap linear SOA *(`NA` on low-power)* | Double-pulse rig + current probe + scope | Trip time (µs) `<` FET withstand; inside linear SOA | `<reading>` | `<...>` | `<...>` |
| **7** | Brake clamp & short-circuit trip/retry | Oscilloscope + current probe | Correct threshold & retry period | `<reading>` | `<...>` | `<...>` |
| **8** | Extended thermal soak + NTC vs. `T_J` comparison | Thermal camera + on-board NTC + `pcb_calc.py therm` | Equilibrium (`dT/dt < 1 °C / 5 min`, min 20–60 min) and **`T_J <= 0.8 * T_J,max`** | `<reading>` | `<min>` | `<...>` |

## Notes & Deviations
- Full cold boot verified from the board's own main power input (not USB alone)?: `yes / no`
- Virtual board / Unicorn ELF verification executed?: `yes / NA (<reason>)`
