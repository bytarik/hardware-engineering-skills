# 04 — Adversarial Multi-Model Design Review

## Table of Contents
- [1. Core Principle & Adversarial Role Rules](#1-core-principle--adversarial-role-rules)
- [2. Three-Stage Workflow: Full Context → Narrow Math → Closure Diff](#2-three-stage-workflow-full-context--narrow-math--closure-diff)
- [3. Reviewers Can Be Wrong: Verification Lessons](#3-reviewers-can-be-wrong-verification-lessons)

---

## 1. Core Principle & Adversarial Role Rules

The agent or engineer who produced a design naturally re-confirms its own assumptions. Use a second independent model (or a fresh read-only subagent) **not to approve, but to find evidence-backed reasons to reject** (`scripts/review_packet.py`):

1. **No praise, summaries, or generic advice:** Hunt defects directly.
2. **Lead with the 3 weakest spots:** Rank the highest-risk flaws first.
3. **Never trust supplied numbers:** Independently recompute **at least 2 critical numbers** and show your math.
4. **Re-question prior approvals:** Explicitly call out if an earlier round approved something flawed.
5. **Required fields on every finding:** `location`, `metric/scenario`, `how to falsify` (which calculation/test disproves it), and `confidence %`. Say *"uncertain"* when unsure — **never invent defects**.
6. ***"No real defect found"* is valid:** Grant `SHIP` / `APPROVE` only after trying and failing to break the design.

---

## 2. Three-Stage Workflow: Full Context → Narrow Math → Closure Diff

- **Embed primary sources programmatically — never paraphrase:** Inject schematics, code, BOM excerpts, and command outputs using `{file:rel/path}` and opt-in `{cmd:...}` in `scripts/review_packet.py`. Manual summaries hide the exact bug you need caught.
- **No credentials in a packet:** a packet leaves your machine. The script refuses names that usually hold credentials (`.env`, `*.key`, `wifi_secrets.h`), binary files, and text with a private key or a known token format. It does not recognise an ordinary password, for example one in `sdkconfig` or in a `#define`, so read the packet before you send it.
- **Say what nobody read:** attach the output of `project_scan.py`, `ledger.py check`, and `run_checks.py <folder>` of the `pcb-design` skill. A reviewer who sees the unread sheets, open pins, and `NOT CHECKED` lines starts where the faults are.
- **Round 1 — Full-system overview:** Share goals, architecture, schematic/code excerpts, measurements, and pass/fail criteria in one view so cross-layer contradictions surface immediately.
- **Round 2 — Narrow quantitative questions:** Ask targeted questions containing formula, result, limit, and verdict (preserves context budget and sharpens math verification).
- **Round 3 — Closure diff:** Send only the diff of applied fixes **plus explicit rationales for rejected objections**. Require two answers: *(1) did each fix genuinely close the original issue? (2) did any fix introduce a NEW bug?*
- **Audit-log hygiene:** Append every round to a timestamped `review-log.md` so accepted fixes and rejected claims stay traceable. Use any available model provider/CLI — keep workflows provider-agnostic.

---

## 3. Reviewers Can Be Wrong: Verification Lessons

Never copy a reviewer suggestion directly into code or hardware — attempt to falsify it with calculation, simulation, or primary documentation first:

| Scenario | Reviewer Claim / Suggestion | Verification Result |
|---|---|---|
| **Short-circuit timer cap** | *"Increase timer cap from 4.7 nF to 100 nF to cool retry pulses."* | **Rejected (`ngspice`):** The same cap discharged through a weak pull-down during fault trip, slowing cut-off from `7 µs → 68 µs` and raising pulse energy `7.4 mJ → 75 mJ`! Raising the *charge resistor* (`1 MΩ → 3 MΩ`) fixed retry cooling without slowing trip. |
| **Inductive load-dump claim** | *"161 V spike occurs on switch-off"* | **Partially accepted:** Normal battery wiring saw only 56 V; feeding the load separately from the battery produced 174 V → added a dedicated TVS only for that fault scenario. |
| **MCU port existence** | *"This STM32 family lacks Port E."* | **Rejected:** Checked the exact 100-pin package XML — Port E existed on that variant. |
| **Competitor capability** | *"Competitor X already decodes & syncs IR state."* | **Rejected:** Vendor's own support documentation contradicted the claim. |
| **Flash utilization** | *"Firmware fills 88% of a 4 MB module."* | **Rejected (actual build):** Measured utilization was `61.8%`. |
| **Standard metric table** | *"IPC-2221B Table 6-1 B2 (31–150 V) is 0.64 mm."* | **Rejected:** Primary metric column specifies `0.6 mm` (`0.64 mm` is an imperial `0.025 in` conversion). |
