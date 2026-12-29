# Proximity & Trace-Drop JSON Schema (`design/proximity.json` & `design/trace-drop.json`)

> Keep all paths relative to the project root. `scripts/pcb_audit.py` uses Python 3.10+ stdlib only, requires no `pcbnew`, and streams past large `(zone ...)` blocks.

## 1. `design/proximity.json` (`pcb_audit.py proximity`)

| Field | Type | Required | Description |
|---|---|---|---|
| `a` | `str` | Yes | First pad: `"<REF>.<PIN>"` (e.g. `"C1.1"`) |
| `b` | `str` | Yes | Second pad: `"<REF>.<PIN>"` (e.g. `"U1.3"`, or KiCad `pinfunction` such as `"U1.VDD"`) |
| `max_mm` | `float` | Yes | Maximum center-to-center distance (mm) |
| `reason` | `str` | Recommended | Physical rationale |

```json
{
  "rules": [
    { "a": "C1.1", "b": "U1.3", "max_mm": 2.0, "reason": "HF decoupling loop inductance" },
    { "a": "D1.1", "b": "J1.1", "max_mm": 5.0, "reason": "TVS directly at input connector" },
    { "a": "Y1.1", "b": "U1.12", "max_mm": 6.0, "reason": "Crystal parasitic capacitance" }
  ]
}
```

## 2. `design/trace-drop.json` (`pcb_audit.py trace-drop`)

> Evaluates routed copper segments and vias only (not filled copper zones; inspect plane bottlenecks with KiCad DRC `connection_width` warnings or a DC current-density solver). Use `--inner-oz` when inner layers differ from outer copper weight.

| Field | Type | Required | Description |
|---|---|---|---|
| `net` | `str` | Yes | KiCad net name (e.g. `"+3V3"`, `"/USB_5V"`) |
| `a`, `b` | `str` | Yes | Start and end pads (`"<REF>.<PIN>"`) |
| `current_a` | `float` | Yes | Continuous design current (A) |
| `max_drop_mv` | `float` | Yes | Maximum allowable voltage drop (mV) |
| `min_width_mm` | `float` | Optional | Minimum allowable segment width along path (mm) |

```json
{
  "rules": [
    { "net": "+3V3", "a": "L1.2", "b": "U1.2", "current_a": 0.35, "max_drop_mv": 45.0, "min_width_mm": 0.4 },
    { "net": "/USB_5V", "a": "J1.A4", "b": "F1.1", "current_a": 0.8, "max_drop_mv": 15.0, "min_width_mm": 0.5 }
  ]
}
```

## 3. Execution

```bash
python3 -B <S>/scripts/pcb_audit.py proximity board.kicad_pcb design/proximity.json
python3 -B <S>/scripts/pcb_audit.py trace-drop board.kicad_pcb design/trace-drop.json --oz 1.0 --temp-c 60
```

- Unknown pins, disconnected nets, or empty rule lists never pass silently — they exit **`rc=2` (`UNCHECKABLE`)**.
- Violations exit **`rc=1`**; all checks passing exits **`rc=0`**.
