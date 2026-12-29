# Netlist Intent Schema (`design/intent.json`)

> Save this file in your project as `design/intent.json`. All file and evidence paths must remain relative to the project root.

## 1. Field Definitions

| Field | Type | Required | Description |
|---|---|---|---|
| `schema_version` | `int` | Yes | Fixed `1` |
| `board` | `str` | Yes | Board name and revision |
| `pin_id_format` | `str` | Yes | `"<REF>.<PIN>"` (e.g. `"U1.12"`, `"SHUNT1.3"`) |
| `must_connect` | `list[obj]` | Yes | Pin pairs that must share the exact same net (`a`, `b`, `reason`) |
| `must_not_connect` | `list[obj]` | Yes | Pin/net pairs that must never merge onto one net (`a`, `b`, `reason`) |
| `must_be_open` | `list[obj]` | Yes | Intentionally open or test-point-only pins (`pin`, `reason`) |

*(Note: `intent_check.py` also accepts a flat JSON map `{"U1.1": "NET_LABEL", ...}` comparing pin grouping equivalence rather than literal net names.)*

## 2. Example `design/intent.json`

```json
{
  "schema_version": 1,
  "board": "example-board-rev0.1",
  "pin_id_format": "<REF>.<PIN>",
  "must_connect": [
    {
      "a": "SHUNT1.3",
      "b": "U5.IN+",
      "reason": "Dedicated Kelvin sense positive input"
    },
    {
      "a": "SHUNT1.4",
      "b": "U5.IN-",
      "reason": "Dedicated Kelvin sense negative input"
    }
  ],
  "must_not_connect": [
    {
      "a": "SW_NODE",
      "b": "+3V3",
      "reason": "Switching node must never merge with logic rail"
    },
    {
      "a": "ESTOP_CH1",
      "b": "ESTOP_CH2",
      "reason": "Single fault must not defeat both safety channels"
    }
  ],
  "must_be_open": [
    {
      "pin": "U1.BOOT_OPT",
      "reason": "Default boot mode; test point only"
    }
  ]
}
```

## 3. Cross-EDA Netlist Usage

- **KiCad 9/10:** Export via `kicad-cli sch export netlist --format kicadxml -o design/gates/netlist.xml board.kicad_sch`, then run `python3 -B <S>/scripts/intent_check.py design/intent.json design/gates/netlist.xml`. Pins may be specified by number (`U5.3`) or function (`U5.IN+`). Unknown pins return `rc=2` rather than passing silently.
- **EasyEDA Pro:** Map exported netlist pins using `<REF>.<PIN>`.
- **Altium Designer:** Compare against `IPC-D-356A`, `EDIF`, or `Protel` netlist exports.
- **Tip:** Critical nets omitted from this file are unverified; always include power-vs-logic and dual-channel safety pairs in `must_not_connect`.
