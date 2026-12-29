# 02 — Live BOM, 4-Tier AVL & Unit Economics

## Table of Contents
- [1. Pareto BOM & Multi-Region Sourcing Matrix](#1-pareto-bom--multi-region-sourcing-matrix)
- [2. Four-Tier Approved Vendor List (AVL) Rules](#2-four-tier-approved-vendor-list-avl-rules)
- [3. Volume Tiers, Fixed Costs & Break-Even Modeling](#3-volume-tiers-fixed-costs--break-even-modeling)

---

## 1. Pareto BOM & Multi-Region Sourcing Matrix

- **Apply Pareto first:** 70–80% of total board cost usually sits in a handful of line items — concentrate sourcing negotiations and alternates there. On small pilot runs (5–20 units), fixed costs (feeder setup, shipping, customs, prototypes) overwhelm tiny passive savings.
- **Live sourcing channels (never lock to 1–2 sites; log retrieval date + currency + FX rate + Incoterms):**

| Channel | Best For | Field Note |
|---|---|---|
| **Nexar / Octopart & TrustedParts (ECIA) APIs** | Cross-distributor authorized stock, datasheets, lifecycle | Preferred Tier 1 triangulation across North America, Europe, and Asia (`05-global-market-and-research-playbook.md`). |
| **JLCPCB / LCSC (`selectSmtComponentList/v2`, unofficial)** | Live stock, Basic vs. Extended feeder class, tiered USD pricing | Unofficial web-catalog JSON endpoint; back off `4 × (i + 1)` s on HTTP `429`, stop on `403`, and confirm on official quotes. |
| **DigiKey / Mouser / Arrow / Farnell / RS / TME / Ozdisan** | Regional fulfillment, EOL/NRND, factory lead times (e.g., 52 weeks), authorized stock | Prefer official APIs or browser inspection; never bypass anti-bot/CAPTCHA gates. |
| **Turnkey PCBA Brokers & Regional EMS** | Consolidated PCB + assembly + customs/VAT invoices | Double-check inner-layer copper weight, mask color tier, and lead-time guarantees. |

- **Triangulate quotes:** Run `scripts/bom_triangulate.py quotes.csv --build-qty 100 --require-multi-region` to normalize Incoterms (`EXW`/`FOB`/`CIF`/`DDP`) into landed USD cost, reject out-of-stock ghost quotes, flag stale (`> 30 d`) or inflated (`> 2x` median) listings, and ensure authorized ECIA coverage.

- **Cost hygiene:** Keep freight, customs duties/tariffs (never assume "exact" without verifying HS code), brokerage/clearance, EMC/safety lab certification, labor, packaging, and warranty reserve on **separate line items**.

---

## 2. Four-Tier Approved Vendor List (AVL) Rules

Assign a second source and explicit interchangeability class to every critical component:

1. **`drop-in`:** Pinout, package, electrical ratings, and temperature grade match 1:1.
2. **`verify-datasheet`:** Minor parametric differences (e.g., `R_DS(on)`, `EAS@I_test`, `Q_g`, input leakage); requires reading the primary English datasheet before approval.
3. **`firmware-change`:** Requires driver, register-map, timing, or calibration updates.
4. **`last-resort-brand`:** Higher-cost authorized-channel backup (tracked as a cost ceiling in the financial model).

**Supply-chain red flags:**
- **Same-name clones:** Catalog listings like `LM5164DDAR(TOKMAS)` or `IPT015N10N5(TOKMAS)` denote third-party vendors sharing a base part number — always verify manufacturer and exact ordering code.
- **Single-letter suffix shifts:** `UCC27517` vs. `UCC27517A` (negative input rating); `LM393` (0–70 °C) vs. `LM2903` (vendor-dependent: onsemi −40 to +105 °C; TI/ST up to +125 °C).
- **`EAS` test-current trap:** Compare MOSFET avalanche ratings only at equivalent test current (`775 mJ @ 150 A` ≠ `481 mJ @ 31 A`).
- **Stock buffer:** Require **`>= 3×`** build demand in live stock, and populate the **production MPN on prototypes** so validation reflects the shipping product.

---

## 3. Volume Tiers, Fixed Costs & Break-Even Modeling

- Always model a volume curve — e.g., **5 / 20 / 50 / 100 / 500 / 1000 units** — using `scripts/unit_economics.py` (pass `--vat-pct` explicitly for tax-inclusive retail markets and `--duty-basis fob|cif` for customs valuation, e.g., `fob` for US 19 U.S.C. 1401a).
- **Minimum gross margin & true net-contribution waterfall:** Aim for **`>= 35%` gross margin** on net (tax-excluded) direct revenue, then subtract **marketplace/payment commission (often charged on tax-inclusive price!)**, outbound shipping, withdrawal/RMA return reserve, and multi-year cloud hosting amortized over volume (`--commission-pct --commission-on-gross --outbound-ship --return-pct --cloud-total`). Run an adverse FX stress test (`--fx-shock-pct 15`) and model distributor discounts (20–35%): a product earning 43% direct gross margin can still lose money per unit on a small 100-unit marketplace batch.
- **Break-even formula:**
  $$\text{Units}_{BE} = \left\lceil \frac{\text{Fixed Cost (EMC + Tooling + NRE)}}{\text{Net Unit Revenue} - \text{Landed Unit Cost}} \right\rceil$$
- **Spreadsheet / report hygiene:** Highlight assumption cells visually, keep all totals formula-driven, place sources and access dates on a dedicated tab, and clearly label any estimated figure.
