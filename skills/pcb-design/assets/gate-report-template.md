# Gate Report — `phase-NN` (`<gate_id>`)

- **Project / Board:** `<board-name>`
- **Revision:** `<0.1>`
- **Date:** `<YYYY-MM-DD HH:MM>`
- **Status:** `INCOMPLETE` *(recordable: `PASS` | `FAIL` | `INCOMPLETE` | `NA`; `BLOCKED` is set automatically by `invalidate` or upstream changes)*
- **Designer:** `<person or agent>`
- **Reviewer:** `<name or fresh adversarial reviewer / second model — must differ from Designer on phase8_adversarial_review>`
- **All prior gates `PASS`/`NA`?:** `yes / no`

## 1. Scope & Exit Criteria

*(Written before the review begins.)*

- Verified in this gate:
- Explicitly **not covered** by this gate:
- Pass criteria:

## 2. Commands Run & Summary Output

```bash
# Example: kicad-cli pcb drc --format json --schematic-parity --severity-all --all-track-errors --exit-code-violations -o design/gates/drc.json board.kicad_pcb
```

- Concise summary (counts, limits, pass/fail — avoid pasting huge raw logs):

## 3. Evidence Files & Calculations

> All evidence file paths must be relative to the project root (no external paths).

| Evidence | File / Relative Path | SHA-256 (first 12) | Result |
|---|---|---|---|
| `<e.g. DRC summary>` | `<design/...>` | `<hash>` | `<0 errors / 0 unconnected>` |

## 4. Adversarial Review / Second-Model Findings

| # | Severity | Claim / Finding | Verification / Falsification Evidence | Decision (`fixed` / `rejected` / `open`) |
|---|---|---|---|---|
| 1 | `<critical/medium/low>` | `<claim>` | `<formula / ngspice / datasheet>` | `<decision>` |

## 5. Tool Blindness & Mutation Check

- Intentional defect injected into custom script/test and result:
- Raw Gerber/drill/netlist inspected instead of 3D renders?: `yes / n/a`

## 6. Open Risks, Assumptions & Human Sign-Off

- Unmeasured assumptions (clearly flagged):
- Items requiring safety / regulatory / ordering approval:
- Deeper regional/technical research still available:
- User checkpoint before advancing: `<sufficient — advance to next phase / expand research first>`
- Decision to advance to next gate:
