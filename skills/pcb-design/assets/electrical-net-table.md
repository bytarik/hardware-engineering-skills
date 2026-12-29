# Electrical Net Table, Intent Assertions & Proximity Template

> Copy this template into your project under `design/` and fill in every row. Never leave cells blank; mark non-applicable items `N/A` with a brief reason. All evidence and reference paths must remain relative to the project root.

## 1. Phase 0 — Electrical Net Table

| Net Name | Reference | Working V | Peak / Transient V | Cont. / Peak I | `dv/dt` | `di/dt` | `T_a` / Insulation Class | Min Creepage / Clearance | Sequencing / PGOOD / Delay | Isolation / Y-Cap / Protection |
|---|---|---|---|---|---|---|---|---|---|---|
| `VBUS` | `GND` | `18–54.6 V` | `<e.g. 68 V>` | `<40 A / 80 A>` | `<e.g. low>` | `<e.g. high>` | `<-20..+60 °C / functional>` | `<e.g. 0.6 / 0.5 mm>` | `<1st / direct>` | `<reverse-pol + fuse I²t & breaking cap + precharge + BMS + TVS>` |
| `<SW_1>` | `GND` | `<0..56 V>` | `<e.g. 85 V>` | `<40 A peak>` | `<V/ns>` | `<A/ns>` | `<...>` | `<...>` | `<...>` | `<tight hot loop + snubber>` |
| `<+3V3>` | `GND` | `<3.3 V>` | `<3.6 V max>` | `<0.4 A>` | `<low>` | `<medium>` | `<...>` | `<standard>` | `<2nd / PGOOD -> nRESET 10 ms>` | `<regulator + TP>` |

### Safety, Regulatory & Export-Control Box
- Mains / `> 60 V DC` / medical / automotive / Li-ion present?: `<yes/no + standard: IEC 62368-1 / 61800-5-1 / 60335-1 / 60601-1 / 62133-2 / UN 38.3 / ISO 26262>`
- Pollution degree, CTI / material group, and altitude: `<PD2/PD3, CTI I/II/IIIa/IIIb, altitude: <=2000 m / >2000 m>`
- Conformal coating: `<none / IEC 60664-3 qualified type and thickness>`
- Target EMC market: `<FCC Part 15 Class B / CE-CISPR 32 Class B / both>`
- Export control & dual-use screen (Wassenaar / US EAR-ITAR / EU 2021/821 / national UAV-ESC list — source: `<URL/edition>`, snapshot date: `<YYYY-MM-DD>`): `<out of scope / civil exemption / counsel opinion required>`
- Environmental envelope (temp, humidity/condensation, `IEC 60068-2-x` vib/shock, IP, salt fog, lifetime): `<op/storage °C, %RH, g/Hz, IPxx, years/hours>`
- Geography, markets & sourcing context: `<manufacturing country, target sales markets, currency/Incoterms, local distributor/fab preferences>`

## 2. Phase 2 — Netlist Intent Assertions (`design/intent.json` source table)

### `must_connect` (Must belong to the exact same net)
- `<U1.12 -> R4.1>` — `<rationale>`
- `<SHUNT1.3 -> U5.IN+>` — `<dedicated Kelvin sense lead>`

### `must_not_connect` (Must never merge onto the same net)
- `<SW_NODE <-> +3V3>` — `<switching node cannot short to logic rail>`
- `<I2C_SDA <-> GND>` — `<guards against silent port/net merge>`
- `<ESTOP_CH1 <-> ESTOP_CH2>` — `<single fault must not kill both safety channels>`

### `must_be_open` (Intentionally unconnected / test-point only)
- `<U1.BOOT_OPT>` — `<rationale>`

## 3. Phase 4 — Mandatory Proximity Pairs (`scripts/pcb_audit.py proximity`; schema: `assets/proximity-resistance-schema.md`)

> Penalize only beyond the limit. Any critical decoupling or protection part omitted here is considered unverified.

| Part.Pin A | Part.Pin B | Max (mm) | Reason |
|---|---|---|---|
| `<C_BYP.1>` | `<U1.3>` | `2.0` | `HF decoupling loop inductance (pad number or pinfunction)` |
| `<TVS1.1>` | `<J_IN.1>` | `5.0` | `clamp surge energy before entering the board` |
| `<DRV1.4>` | `<Q_HS.1>` | `12.0` | `gate-drive loop inductance & ringing` |
| `<SHUNT1.3>` | `<U_SENSE.4>` | `15.0` | `Kelvin pair symmetry & noise rejection` |
| `<X1.1>` | `<U1.12>` | `6.0` | `crystal parasitic capacitance` |
