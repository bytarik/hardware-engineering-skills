---
name: hardware-product-engineering
description: >-
  Commercial electronic hardware product engineering skill covering market & app-store review
  mining, global IP/regulatory/OSS license screening, customer discovery, currency-agnostic
  multi-region BOM/AVL unit economics and break-even modeling, 3-layer pre-silicon embedded
  firmware verification (ASan/UBSan + fuzzing, Unicorn/QEMU ELF, mutation testing), IoT factory
  provisioning and signed OTA security, and adversarial multi-model design review. For standalone
  PCB schematic, layout, routing, Gerber, EMC, or HV isolation design, use the pcb-design skill
  instead.
license: MIT
compatibility: >-
  Python 3.10+ (stdlib-only scripts); optional clang/ASan, Unicorn, QEMU, PlatformIO/ESP-IDF
metadata:
  author: bytarik
  version: "1.0.0"
---

# Hardware Product Engineering (`hardware-product-engineering`)

The goal is not a prototype sitting on a shelf, but a **shippable commercial hardware product**:
market-validated, unit-economics-sound on live quotes, firmware-verified before silicon arrives,
provisioned securely for the factory, and stress-tested by adversarial multi-model review.

## 1. Mode Selection

| Mode | Objective Trigger | Path |
|---|---|---|
| **Mode A — Point Analysis** | Single competitor comparison, app-store review scan, unit-cost/break-even check, or one adversarial review packet | Load only the **1 relevant reference** and run `scripts/unit_economics.py` or `scripts/review_packet.py`. |
| **Mode B — Audit / Pre-Silicon QA** | BOM/cost revision on an existing product, 3-layer firmware verification, or IoT factory/security audit | Apply reference `02`, `03`, or `04`; require mutation proof for every new test suite. |
| **Mode C — Zero-to-Production Product** | Taking a new hardware concept to pilot and volume manufacturing | Advance **Gate 1 → Gate 6** sequentially (hand standalone PCB/schematic work to `pcb-design`). |

## 2. Nine Non-Negotiable Red Lines

1. **Live source + date:** Record pricing, stock, and regulations with their live source and retrieval date; explicitly label estimates as *"estimate"* and gaps as *"not found"*.
2. **Falsify *"only we have it"* before publishing:** Actively search global and regional competitors for counter-evidence.
3. **Never gate life safety on cloud or AI:** Gas, water, mains cut-off, and emergency-stop logic run locally via deterministic rules; AI may only advise.
4. **Never claim to replace certified safety gear:** Do not claim to replace certified gas alarms, seismic valves, or RCD/GFCI breakers; position as a complementary layer.
5. **Customer validation gate:** Before spending capital on tooling or volume builds, interview **5–10 end users and (where applicable) 3 installers/technicians** and confirm at least **3 say *"I would buy"* after seeing the real price**.
6. **3-layer pre-silicon verification:** Pure logic (`ASan/UBSan` + fuzz/stress), real compiled ELF (Unicorn/QEMU + physics model), and mutation testing must all pass; prove the pre-fix code fails the new test.
7. **Evidence-backed adversarial review:** Task a second model to hunt defects, not praise; treat reviewer suggestions as claims closed by math, simulation, or primary documentation.
8. **Secure factory provisioning & updates:** Unique per-device credentials (excluding ambiguous glyphs), signed immutable OTA + A/B rollback, and physical-button confirmation for BLE provisioning.
9. **Never settle for built-in examples — adapt to the user's country/market and confirm before advancing:** Treat pre-listed marketplaces, review feeds, distributors, IP registries, and regulatory bodies as a baseline only. Ask for the user's country, manufacturing location, target markets, local languages, currency/tax rules, and distribution channels whenever unspecified; proactively search for live local competitors, labs, EMS/packaging vendors, and statutory texts for that exact jurisdiction; pause at **Gates 1, 2, 3, and 6** in Mode C (and at audit completion in Mode B) to report verified evidence, open gaps, and optional deeper probes, then ask whether coverage is sufficient to advance. *(Unattended fallback: log open gaps and pause. Skip redundant checkpoints in Mode A.)*

## 3. Six-Gate Commercial Product Flow (Mode C)

| Gate | Objective | Read | Exit Evidence / Tool |
|---|---|---|---|
| **1 — Market & Compliance** | Store-review mining, 4-region competitors, trademarks (Nice 9/11/35/42), regulations & OSS licenses, ecosystem | [01-market-reviews-compliance-ecosystem.md](references/01-market-reviews-compliance-ecosystem.md), [05-global-market-and-research-playbook.md](references/05-global-market-and-research-playbook.md) | Sourced report, *"only we have it"* counter-test |
| **2 — Customer Discovery** | 5–10 users / 3 technicians interviewed, keep/cut/integrate feature matrix, 10–15 unit closed beta plan | [01-market-reviews-compliance-ecosystem.md](references/01-market-reviews-compliance-ecosystem.md), [product-decision-and-interview-template.md](assets/product-decision-and-interview-template.md) | Completed tally (`>= 3 "I would buy"`) |
| **3 — Cost & AVL** | Multi-region triangulated quotes, 4-tier AVL, Incoterms landed cost, net contribution & FX shock | [02-live-bom-avl-unit-economics.md](references/02-live-bom-avl-unit-economics.md), [05-global-market-and-research-playbook.md](references/05-global-market-and-research-playbook.md) | `scripts/bom_triangulate.py` + `scripts/unit_economics.py` |
| **4 — Hardware Design** | Schematic, placement, routing, EMC, HV isolation, and release package | Hand off to `pcb-design` skill | `pcb-design` `manifest --strict` |
| **5 — Firmware & Factory** | 3-layer pre-silicon tests, outage/RAM/security checks, unique NVS ID & signed OTA | [03-pre-silicon-firmware-and-iot-factory.md](references/03-pre-silicon-firmware-and-iot-factory.md) | `ASan`/fuzz + ELF/vector + mutation logs |
| **6 — Adversarial Sign-Off** | Source-embedded multi-model critique rounds & closure sign-off | [04-adversarial-multi-model-review.md](references/04-adversarial-multi-model-review.md) | `scripts/review_packet.py` audit log |

## 4. Quick Commands (`<S>` = directory containing this `SKILL.md`)

```bash
# Currency-agnostic unit economics, true net contribution, FX shock & break-even
python3 -B <S>/scripts/unit_economics.py \
  --bom-usd 10.71 --pcb-usd 1.80 --pcba-usd 2.50 --enclosure-usd 3.00 \
  --customs-pct 10 --shipping-usd 1.86 --currency USD --fx-rate 1.0 \
  --sale-price 49.00 --vat-pct 20 --dealer-pct 25 --fixed-cost 5000 \
  --commission-pct 3.5 --outbound-ship 2.0 --return-pct 4 --cloud-total 400 \
  --fx-shock-pct 15 --qty 5,20,100,500

# Multi-region BOM quote triangulation (Incoterms landed cost, staleness, ghost & channel check)
python3 -B <S>/scripts/bom_triangulate.py quotes.csv --build-qty 100 --require-multi-region

# Build source-embedded adversarial review packet and append audit log
python3 -B <S>/scripts/review_packet.py --template prompt.txt --root <project> --role adversarial --print
python3 -B <S>/scripts/review_packet.py --template prompt.txt --root <project> --role signoff --log reports/review-log.md

# After modifying this skill: regression tests + package validation
python3 -B <S>/scripts/run_tests.py
```

## 5. Reference & Asset Map

- **References (`references/`):** `01` market/reviews/compliance/ecosystem | `02` live BOM/AVL/unit economics | `03` 3-layer pre-silicon firmware & IoT factory | `04` adversarial multi-model review | `05` 4-region directory, 4-tier search playbook & post-mortems.
- **Templates (`assets/`):** `product-decision-and-interview-template.md`.
