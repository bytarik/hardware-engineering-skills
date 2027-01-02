# One-Command Check List (`checks.json`)

`scripts/run_checks.py` runs these checks in parallel and returns one verdict: `0` clean, `1` violation, `2` something could not be checked. A check that cannot run is never counted as a pass.

Start without this file: `run_checks.py <project folder>` runs everything that needs no configuration and adds the files it finds in `design/`. Write `checks.json` when a project needs its own limits, net names, or extra checks.

```json
{
  "board": "board.kicad_pcb",
  "checks": [
    { "name": "board-graph", "run": ["board_graph.py", "check", "design/board-graph.json", "design/gates/netlist.xml", "--board", "board.kicad_pcb"] },
    { "name": "intent", "run": ["intent_check.py", "design/intent.json", "design/gates/netlist.xml"] },
    { "name": "netlist-screening", "run": ["netlist_rules.py", "design/gates/netlist.xml", "--rails", "design/rails.json", "--bom", "release/bom.csv", "--min-coverage", "60"] },
    { "name": "decoupling", "run": ["pcb_audit.py", "decoupling", "board.kicad_pcb", "--netlist", "design/gates/netlist.xml"] },
    { "name": "assembly", "run": ["pcb_audit.py", "assembly-limits", "board.kicad_pcb", "--min-board", "70x70"] },
    { "name": "return-path", "run": ["pcb_audit.py", "return-path", "board.kicad_pcb", "--nets", "CLK|SCK|USB|PWM"] },
    { "name": "re-route", "run": ["pcb_audit.py", "layout-diff", "design/accepted.kicad_pcb", "board.kicad_pcb", "--nets", "SW|GATE|SENSE"] },
    { "name": "open-vias", "run": ["gerber_audit.py", "open-vias", "release/gerbers.zip"] },
    { "name": "copper", "run": ["copper_solver.py", "board.kicad_pcb", "design/copper.json", "--outer-oz", "1", "--inner-oz", "0.5"], "allow_uncheckable": true }
  ]
}
```

- Paths are relative to `--root` (default: current directory). Only scripts bundled with this skill can be listed.
- `allow_uncheckable` turns return code 2 into `SKIPPED` for that check; use it only with a written reason. Crashes, timeouts, and wrong arguments are `ERROR` and cannot be skipped.
- `--out design/gates/checks` writes `checks.json` and `checks.sarif`; GitHub code scanning accepts the SARIF file. KiCad files have no useful line numbers, so findings point at the board file and carry the part, net, and coordinates in the text.

## `rails.json` (used by `netlist_rules.py`)

Regex on the net name without its sheet path, mapped to `[min, max]` volts in normal use, or `[min, max, surge]` where a clamp lets more through for a moment. Capacitors are judged with the highest number, the stand-off of a TVS with `max`:

```json
{ "VBAT|VBUS": [0, 60], "\\+3V3A?": [0, 3.6], "\\+5V": [0, 5.5] }
```

## `copper.json` (used by `copper_solver.py`)

```json
{ "rules": [ { "net": "/VOUT", "a": ["Q1.5", "Q1.6"], "b": ["J1.3"], "current_a": 3.0, "max_drop_mv": 50 } ] }
```

List every pin that really carries the current; pads are treated as equipotential. Add `--grid-mm 0.1` when the reported grid spread exceeds 15%.
