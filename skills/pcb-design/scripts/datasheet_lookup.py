#!/usr/bin/env python3
"""Deterministic offline canonical datasheet/errata/PCN URL and 4-region search-plan builder.

Zero network calls. Uses Python 3.10+ standard library only.
Exit codes: 0 ok | 2 invalid input.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus


def _fail(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return 2


def _norm_mpn(mpn: str) -> str:
    return re.sub(r"\s+", "", mpn.strip())


def _base_part(mpn: str) -> str:
    return re.sub(r"\([^)]*\)", "", _norm_mpn(mpn))


def _vendor_slug(mpn: str) -> str:
    return _base_part(mpn).lower()


def _ti_family_slug(mpn: str) -> str:
    """Strip common TI package/reel suffixes to guess base datasheet PDF slug (unverified candidate)."""
    s = _base_part(mpn).lower()
    return re.sub(r"(ddar|ddcr|dbvr|rger|pwpr|dgkr|dgnr|drgr|qdrq1|dr|d)$", "", s) or s


def _espressif_family_slug(mpn: str) -> str:
    """Strip ESP32 flash/PSRAM suffixes (-N8, -N16R8) to form family datasheet slug (unverified)."""
    s = _base_part(mpn).lower()
    return re.sub(r"-(n\d+(r\d+)?|h\d+)$", "", s) or s


def _all_matching_vendors(mpn: str) -> list[str]:
    up = _base_part(mpn).upper()
    hits: list[str] = []
    for vid, meta in VENDORS.items():
        if vid == "generic":
            continue
        if any(re.match(pat, up) for pat in meta["patterns"]):
            hits.append(vid)
    return hits


def _ref_priority(refs: list[str]) -> int:
    if not refs:
        return 1
    first = refs[0].upper()
    m = re.match(r"^[A-Z]+", first)
    pref = m.group(0) if m else ""
    if pref in {"U", "IC", "Q", "M", "T", "DRV", "REG", "MOD"}:
        return 0
    if pref in {"D", "CR", "L", "Y", "X", "J", "P", "F", "K", "RL", "BT", "SW", "S", "LED"}:
        return 1
    return 2


def _read_csv_sniff(path: Path) -> list[list[str]]:
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    if not lines:
        return []
    sample = "\n".join(lines[:10])
    delim = ","
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        if lines[0].count(";") > lines[0].count(","):
            delim = ";"
        elif lines[0].count("\t") > lines[0].count(","):
            delim = "\t"
    return list(csv.reader(lines, delimiter=delim))


VENDORS: dict[str, dict[str, Any]] = {
    "ti": {
        "name": "Texas Instruments",
        "site": "ti.com",
        "patterns": [r"^(TPS|TLV|LM[123456789]|INA|DRV|SN74|TCA|MSP|CC[123]|UCC|ISO|REF|OPA|ADS|BQ|LP[235]|AMC|THS|LMK|TXB|TXS|TMP|OPT|TUSB|PCM)"],
        "urls": lambda m: {
            "datasheet_family_candidate_unverified": f"https://www.ti.com/lit/ds/symlink/{_ti_family_slug(m)}.pdf",
            "product": f"https://www.ti.com/product/{quote(_ti_family_slug(m).upper())}",
            "errata_search": f"https://www.ti.com/sitesearch/en-us/docs/universalsearch.tsp?langPref=en-US#q={quote_plus(_base_part(m) + ' errata')}",
            "pcn_portal": "https://www.ti.com/support-quality/quality-policies-procedures/product-change-notification.html",
        },
    },
    "st": {
        "name": "STMicroelectronics",
        "site": "st.com",
        "patterns": [r"^(STM32|STM8|STSPIN|STUSB|STL|STD|STP|STPS|STTH|L6[234]|L29[38]|L78|LD11|VL53|LPS2|LSM6|LIS2|LIS3|USBLC|SMBJ|SMAJ|ESDA|VN[DQP])"],
        "urls": lambda m: {
            "product": f"https://www.st.com/{quote(_vendor_slug(m))}",
            "datasheet_search": f"https://www.st.com/content/st_com/en/search.html#q={quote_plus(_base_part(m) + ' datasheet')}-t=resources",
            "errata_pattern": "https://www.st.com/resource/en/errata_sheet/<ESxxxx>.pdf",
            "errata_search": f"https://www.st.com/content/st_com/en/search.html#q={quote_plus(_base_part(m) + ' errata')}-t=resources",
        },
    },
    "infineon": {
        "name": "Infineon Technologies",
        "site": "infineon.com",
        "patterns": [r"^(IPT|IPB|IPP|IPW|IPA|IRF|IRL|IR21|IRS|IAUT|IMZ|IKW|IKZ|BSP|BTS|BTT|TLE|XMC|CY[78]|PSOC|TC[23])"],
        "urls": lambda m: {
            "product": f"https://www.infineon.com/{quote(_vendor_slug(m))}",
            "search": f"https://www.infineon.com/cms/en/search.html#!term={quote_plus(_base_part(m))}",
            "pcn_portal": "https://www.infineon.com/cms/en/product/quality/pcn/",
        },
    },
    "adi": {
        "name": "Analog Devices / Maxim",
        "site": "analog.com",
        "patterns": [r"^(AD[0-9]|ADG|ADM|ADP|ADR|ADXL|ADUM|LTC|LT[0-9]|MAX[0-9]|LTM|DS[1234])"],
        "urls": lambda m: {
            "product": f"https://www.analog.com/en/products/{quote(_vendor_slug(m))}.html",
            "search": f"https://www.analog.com/en/search.html?q={quote_plus(_base_part(m))}",
            "pcn_portal": "https://www.analog.com/en/support/quality-and-reliability/product-change-notifications.html",
        },
    },
    "microchip": {
        "name": "Microchip Technology",
        "site": "microchip.com",
        "patterns": [r"^(PIC|DSPIC|ATMEGA|ATTINY|ATSAM|SAM[DECVL]|MCP[0-9]|LAN[0-9]|ENC28|MIC[0-9]|24LC|25LC|USB25)"],
        "urls": lambda m: {
            "product": f"https://www.microchip.com/en-us/product/{quote(_base_part(m).upper())}",
            "pcn_portal": "https://www.microchip.com/pcn",
            "errata_pattern": "DS80000xxx / DS0000xxxx on product Documentation > Errata tab",
        },
    },
    "nxp": {
        "name": "NXP Semiconductors",
        "site": "nxp.com",
        "patterns": [r"^(LPC|MIMX|IMX|MK[0-9LV]|MCX|S32|PCA9[0-9]|PCF[0-9]|NTAG|PN5[0-9]|TJA1[0-9])"],
        "urls": lambda m: {
            "search": f"https://www.nxp.com/search?keyword={quote_plus(_base_part(m))}",
            "errata_pattern": f"https://www.nxp.com/docs/en/nxp/errata/{quote(_base_part(m))}_ES.pdf",
            "pcn_portal": "https://www.nxp.com/support/support/product-change-notices:PCN",
        },
    },
    "onsemi": {
        "name": "onsemi",
        "site": "onsemi.com",
        "patterns": [r"^(NCP|NCV|NTMFS|NTJD|FQP|FQD|FDS|MMBT|2N7002|1N4148|BAV|BAS|BC8|SZ[0-9]|MBRD|MBR[0-9]|CAT24|NUP|ESD[579])"],
        "urls": lambda m: {
            "datasheet": f"https://www.onsemi.com/pdf/datasheet/{quote(_vendor_slug(m))}-d.pdf",
            "search": f"https://www.onsemi.com/design/technical-documentation?q={quote_plus(_base_part(m))}",
            "pcn_portal": "https://www.onsemi.com/design/support/pcn",
        },
    },
    "nexperia": {
        "name": "Nexperia",
        "site": "nexperia.com",
        "patterns": [r"^(74LVC|74HC|74HCT|74AHC|74AHCT|PMV|PSMN|BUK|PDTC|PDTA|PUSB|IP4220|BAT54|BZT52|PESD|PMEG)"],
        "urls": lambda m: {
            "product": f"https://www.nexperia.com/products/{quote(_base_part(m).upper())}",
            "search": f"https://www.nexperia.com/search?q={quote_plus(_base_part(m))}",
            "pcn_portal": "https://www.nexperia.com/about/quality/pcn-portal",
        },
    },
    "espressif": {
        "name": "Espressif Systems",
        "site": "espressif.com",
        "patterns": [r"^ESP(32|8266)"],
        "urls": lambda m: {
            "datasheet_family_candidate_unverified": f"https://www.espressif.com/documentation/{quote(_espressif_family_slug(m))}_datasheet_en.pdf",
            "docs_portal": "https://www.espressif.com/en/support/documents/technical-documents",
            "errata_portal": "https://www.espressif.com/en/support/documents/advisories",
        },
    },
    "nordic": {
        "name": "Nordic Semiconductor",
        "site": "nordicsemi.com",
        "patterns": [r"^NRF(5[1234]|9[12]|70|21)"],
        "urls": lambda m: {
            "docs_portal": "https://docs.nordicsemi.com/",
            "search": f"https://www.nordicsemi.com/search#q={quote_plus(_base_part(m))}",
            "pdf_base": "https://infocenter.nordicsemi.com/pdf/",
        },
    },
    "vishay": {
        "name": "Vishay Intertechnology",
        "site": "vishay.com",
        "patterns": [r"^(SI[0-9]|WSLP|WSL[0-9]|CRCW|VSM[BY]|VOM[0-9]|VO[0-9]|SM[ABJ][0-9]|TNPW|MCT|MMA|SIA|SQJ|SUM|SUD)"],
        "urls": lambda m: {
            "search": f"https://www.vishay.com/en/search/?query={quote_plus(_base_part(m))}",
            "doc_pattern": "https://www.vishay.com/doc?<DocNumber>",
        },
    },
    "littelfuse": {
        "name": "Littelfuse",
        "site": "littelfuse.com",
        "patterns": [r"^(0[0-9]{3}|SMBJ|SMAJ|SMDJ|P6KE|1\.5KE|SP[0-9]|MEGA|MIDI|298|998|0451|0452|1206L|1812L|2920L|V[0-9]+LA)"],
        "urls": lambda m: {
            "search": f"https://www.littelfuse.com/search-results.aspx#q={quote_plus(_base_part(m))}",
            "note": "Littelfuse PDFs use asset GUIDs; resolve direct PDF link via Octopart/TrustedParts or product page.",
        },
    },
    "diodes": {
        "name": "Diodes Incorporated",
        "site": "diodes.com",
        "patterns": [r"^(DMN|DMP|DMG|AP[0-9]|AL[0-9]|PAM|PI3|ZVN|ZXTN|B[123][246]0|SB[1235]|SS[1235]|DDZ|PTVS)"],
        "urls": lambda m: {
            "search": f"https://www.diodes.com/search/?q={quote_plus(_base_part(m))}",
            "pdf_base": "https://www.diodes.com/assets/Datasheets/",
        },
    },
    "wurth": {
        "name": "Wurth Elektronik",
        "site": "we-online.com",
        "patterns": [r"^(744|742|749|750|760|860|885|613|687|691|824)[0-9]{4,}$"],
        "urls": lambda m: {
            "datasheet": f"https://www.we-online.com/catalog/datasheet/{quote(_base_part(m))}.pdf",
            "product": f"https://www.we-online.com/en/search?q={quote_plus(_base_part(m))}",
        },
    },
    "jst": {
        "name": "JST",
        "site": "jst-mfg.com",
        "patterns": [r"^(PH|XH|GH|SH|ZH|EH|VH|SM)[0-9]{2}|^[BS][0-9]+B-(PH|XH|GH|SH|ZH|EH|VH)"],
        "urls": lambda m: {
            "search": f"https://www.jst-mfg.com/product/index.php?keyword={quote_plus(_base_part(m))}",
            "pdf_pattern": "https://www.jst-mfg.com/product/pdf/eng/e<Series>.pdf",
        },
    },
    "generic": {
        "name": "Generic / Unmatched Vendor",
        "site": "",
        "patterns": [],
        "urls": lambda m: {
            "note": "No vendor prefix rule matched; use Tier 1/2 aggregators and search queries below.",
        },
    },
}


def detect_vendor(mpn: str, override: str = "auto") -> str:
    if override and override != "auto":
        key = override.strip().lower()
        if key not in VENDORS:
            raise ValueError(f"Unknown vendor '{override}'. Valid: {', '.join(sorted(VENDORS))}")
        return key
    up = _base_part(mpn).upper()
    for vid, meta in VENDORS.items():
        if vid == "generic":
            continue
        for pat in meta["patterns"]:
            if re.match(pat, up):
                return vid
    return "generic"


def _parse_extra_sites(raw_sites: list[str] | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for entry in raw_sites or []:
        if "=" not in entry:
            raise ValueError(f"Invalid --extra-site '{entry}' (expected label=https://...{{mpn}}...).")
        label, url = entry.split("=", 1)
        label = label.strip()
        url = url.strip()
        if not re.match(r"^[A-Za-z0-9_-]+$", label):
            raise ValueError(f"Invalid --extra-site label '{label}' (use alphanumeric, '_', or '-').")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"Invalid --extra-site URL '{url}' (must start with http:// or https://).")
        if "{mpn}" not in url:
            raise ValueError(f"Invalid --extra-site URL '{url}' (must contain '{{mpn}}' placeholder).")
        parsed[label] = url
    return parsed


def _norm_country(country: str | None) -> str | None:
    if country is None:
        return None
    cleaned = country.strip()
    if not cleaned:
        raise ValueError("--country must not be empty or whitespace.")
    return cleaned


def build_lookup(
    mpn: str,
    vendor_override: str = "auto",
    country: str | None = None,
    extra_sites: dict[str, str] | None = None,
) -> dict[str, Any]:
    raw_mpn = _norm_mpn(mpn)
    if not raw_mpn:
        raise ValueError("MPN must not be empty.")
    target_country = _norm_country(country)
    vid = detect_vendor(raw_mpn, vendor_override)
    meta = VENDORS[vid]
    base = _base_part(raw_mpn)
    q = quote_plus(base)

    # Detect suspected alternate-vendor clone suffix like PART(VENDOR)
    clone_match = re.search(r"\(([^)]+)\)", raw_mpn)
    clone_note = clone_match.group(1).strip() if clone_match else None

    distributors: dict[str, dict[str, str]] = {
        "aggregators": {
            "octopart": f"https://octopart.com/search?q={q}",
            "trustedparts_ecia": f"https://www.trustedparts.com/en/search/{quote(base)}",
            "findchips": f"https://www.findchips.com/search/{quote(base)}",
        },
        "north_america": {
            "digikey": f"https://www.digikey.com/en/products/result?keywords={q}",
            "mouser": f"https://www.mouser.com/c/?q={q}",
        },
        "europe": {
            "tme": f"https://www.tme.eu/en/katalog/?search={q}",
            "farnell": f"https://uk.farnell.com/search?st={q}",
            "rs": f"https://uk.rs-online.com/web/c/?searchTerm={q}",
        },
        "asia": {
            "lcsc": f"https://www.lcsc.com/search?q={q}",
            "chip1stop_jp": f"https://www.chip1stop.com/USA/en/product/search?keyword={q}",
        },
        "turkey_mena": {
            "ozdisan": f"https://www.ozdisan.com/en/search?q={q}",
            "mouser_tr": f"https://www.mouser.com.tr/c/?q={q}",
            "digikey_tr": f"https://www.digikey.com.tr/en/products/result?keywords={q}",
        },
    }
    if extra_sites:
        distributors["custom"] = {k: v.replace("{mpn}", q) for k, v in extra_sites.items()}

    site_clause = f"site:{meta['site']} " if meta["site"] else ""
    queries = {
        "datasheet_en": f'{site_clause}filetype:pdf "{base}" datasheet',
        "errata": f'{site_clause}"{base}" errata',
        "lifecycle_pcn": f'"{base}" ("PCN" OR "NRND" OR "EOL" OR "End of Life")',
        "appnote_limits": f'"{base}" ("application note" OR "SOA" OR "thermal" OR "derating")',
    }
    matches = _all_matching_vendors(raw_mpn)
    alt_vendors = [m for m in matches if m != vid]
    if target_country:
        queries["local_distributors"] = f'"{base}" authorized electronic component distributor "{target_country}"'
        queries["local_pcba_ems"] = f'PCB fabrication PCBA assembly EMS "{target_country}"'
        queries["local_compliance"] = f'electronics EMC safety radio type approval regulation "{target_country}"'

    rec: dict[str, Any] = {
        "mpn": raw_mpn,
        "base_mpn": base,
        "vendor_id": vid,
        "vendor_name": meta["name"],
        "alternate_vendor_matches": alt_vendors,
        "suspected_clone_suffix": clone_note,
        "manufacturer_urls": meta["urls"](raw_mpn),
        "distributor_urls": distributors,
        "search_queries": queries,
        "compliance_note": "If any portal returns HTTP 403, CAPTCHA, or login wall, never bypass it -- switch to another Tier 1-3 source or mark UNVERIFIED.",
    }
    if target_country:
        rec["target_country"] = target_country
    return rec


def _print_lookup(rec: dict[str, Any]) -> None:
    country_txt = f" | Target country: {rec['target_country']}" if rec.get("target_country") else ""
    print(f"MPN: {rec['mpn']} (base: {rec['base_mpn']}) | Vendor: {rec['vendor_name']} [{rec['vendor_id']}]{country_txt}")
    if rec["suspected_clone_suffix"]:
        print(f"  [WARN] Parenthetical vendor suffix '{rec['suspected_clone_suffix']}' -- verify exact OEM/ordering code!")
    print("  Manufacturer URLs:")
    for k, v in rec["manufacturer_urls"].items():
        print(f"    {k}: {v}")
    print("  4-Region Distributor & Aggregator URLs:")
    for region, links in rec["distributor_urls"].items():
        joined = " | ".join(f"{name}: {url}" for name, url in links.items())
        print(f"    [{region}] {joined}")
    print("  Targeted Search Queries:")
    for k, v in rec["search_queries"].items():
        print(f"    {k}: {v}")


def _pick_col(headers: list[str], candidates: list[str]) -> int | None:
    norm = [re.sub(r"[^a-z0-9]+", "", h.strip().lower()) for h in headers]
    for cand in candidates:
        c = re.sub(r"[^a-z0-9]+", "", cand.lower())
        for idx, h in enumerate(norm):
            if h == c:
                return idx
    for cand in candidates:
        c = re.sub(r"[^a-z0-9]+", "", cand.lower())
        for idx, h in enumerate(norm):
            if c and c in h:
                return idx
    return None


def _split_refs(raw: str) -> list[str]:
    return [tok.strip() for tok in re.split(r"[,;\s]+", raw.strip()) if tok.strip()]


def cmd_urls(args: argparse.Namespace) -> int:
    try:
        extra = _parse_extra_sites(args.extra_site)
        rec = build_lookup(args.mpn, args.vendor, country=args.country, extra_sites=extra)
    except ValueError as exc:
        return _fail(str(exc))
    if args.json:
        print(json.dumps(rec, indent=2))
    else:
        _print_lookup(rec)
    return 0


def cmd_bom_plan(args: argparse.Namespace) -> int:
    if args.top < 0:
        return _fail("--top must be >= 0 (0 = include all parts).")
    try:
        target_country = _norm_country(args.country)
        extra = _parse_extra_sites(args.extra_site)
    except ValueError as exc:
        return _fail(str(exc))
    bom_path = Path(args.bom)
    if not bom_path.is_file():
        return _fail(f"BOM file not found: {bom_path}")
    try:
        rows = _read_csv_sniff(bom_path)
    except (OSError, UnicodeDecodeError) as exc:
        return _fail(f"Cannot read BOM CSV: {exc}")
    if len(rows) < 2:
        return _fail("BOM CSV must include a header row and at least one part row.")

    headers = rows[0]
    i_ref = _pick_col(headers, ["designator", "reference", "refdes", "ref"])
    i_mpn = _pick_col(headers, ["mpn", "manufacturerpartnumber", "partnumber", "comment", "value"])
    i_mfg = _pick_col(headers, ["manufacturer", "mfr", "mfg", "brand"])
    i_lcsc = _pick_col(headers, ["lcsc", "lcscpart", "sku", "supplierpart"])
    i_qty = _pick_col(headers, ["qty", "quantity", "count"])
    if i_mpn is None:
        return _fail(f"BOM CSV lacks an MPN/Comment/Value column. Headers: {headers}")

    grouped: dict[str, dict[str, Any]] = {}
    missing_mpn_rows = 0
    for row in rows[1:]:
        if not any(c.strip() for c in row):
            continue
        def _cell(idx: int | None) -> str:
            return row[idx].strip() if (idx is not None and idx < len(row)) else ""
        mpn_val = _cell(i_mpn)
        if not mpn_val:
            missing_mpn_rows += 1
            continue
        refs = _split_refs(_cell(i_ref)) if i_ref is not None else []
        qty = len(refs) if refs else 1
        if i_qty is not None and _cell(i_qty):
            try:
                parsed_qty = int(float(_cell(i_qty)))
                if parsed_qty > 0:
                    qty = parsed_qty
            except ValueError:
                pass
        key = _norm_mpn(mpn_val).upper()
        ent = grouped.setdefault(key, {
            "mpn": mpn_val,
            "manufacturer": _cell(i_mfg),
            "lcsc": _cell(i_lcsc),
            "qty": 0,
            "refs": [],
        })
        ent["qty"] += qty
        ent["refs"].extend(refs)

    if not grouped:
        return _fail("No valid MPN entries found in BOM CSV.")

    ordered = sorted(grouped.values(), key=lambda e: (_ref_priority(e["refs"]), -e["qty"], e["mpn"]))
    ranked = ordered if args.top == 0 else ordered[: args.top]
    dropped = len(ordered) - len(ranked)
    items: list[dict[str, Any]] = []
    clone_warnings = 0
    for ent in ranked:
        rec = build_lookup(ent["mpn"], "auto", country=target_country, extra_sites=extra)
        rec["qty"] = ent["qty"]
        rec["refs"] = ent["refs"][:10]
        rec["bom_manufacturer"] = ent["manufacturer"]
        rec["lcsc"] = ent["lcsc"]
        if rec["suspected_clone_suffix"]:
            clone_warnings += 1
        items.append(rec)

    summary: dict[str, Any] = {
        "bom_file": str(bom_path.name),
        "unique_parts": len(grouped),
        "included_parts": len(items),
        "omitted_parts": dropped,
        "missing_mpn_rows": missing_mpn_rows,
        "suspected_clone_count": clone_warnings,
        "items": items,
    }
    if target_country:
        summary["target_country"] = target_country

    if args.out:
        out_p = Path(args.out)
        if out_p.exists() and out_p.is_dir():
            return _fail(f"--out points to a directory: {out_p}")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        try:
            if out_p.suffix.lower() == ".md":
                selected_regs = [r.strip().lower() for r in args.regions.split(",") if r.strip()]
                reg_cols: list[tuple[str, tuple[str, str]]] = [
                    ("ECIA", ("aggregators", "trustedparts_ecia")),
                ]
                col_defs = {
                    "na": ("DigiKey", ("north_america", "digikey")),
                    "eu": ("TME", ("europe", "tme")),
                    "asia": ("LCSC", ("asia", "lcsc")),
                    "jp": ("Chip1Stop", ("asia", "chip1stop_jp")),
                    "tr": ("Ozdisan", ("turkey_mena", "ozdisan")),
                }
                for code in selected_regs:
                    if code in col_defs:
                        reg_cols.append(col_defs[code])
                if target_country:
                    tc_ascii = unicodedata.normalize("NFKD", target_country).encode("ascii", "ignore").decode("ascii").lower()
                else:
                    tc_ascii = ""
                if tc_ascii and any(k in tc_ascii for k in ("turk", "mena")) and "tr" not in selected_regs:
                    reg_cols.append(col_defs["tr"])
                if tc_ascii and "japan" in tc_ascii and "jp" not in selected_regs:
                    reg_cols.append(col_defs["jp"])
                custom_labels = list((extra or {}).keys())
                hdr_cols = ["MPN", "Qty", "Vendor", "Clone Check", "Datasheet / Search"] + [lbl for lbl, _ in reg_cols] + custom_labels
                sep_cols = ["---", "---:", "---", "---", "---"] + ["---"] * (len(reg_cols) + len(custom_labels))
                meta_line = (
                    f"- Source: `{summary['bom_file']}` | Unique parts: {summary['unique_parts']} | "
                    f"Included: {summary['included_parts']} | Omitted: {dropped} | "
                    f"Missing MPN rows: {missing_mpn_rows} | Suspected clone suffixes: {clone_warnings}"
                )
                if target_country:
                    meta_line += f" | Target country: `{target_country}`"
                lines = ["# BOM Datasheet & Regional Lookup Plan", "", meta_line]
                if target_country and items:
                    lines.extend([
                        "",
                        f"## Local Discovery Queries ({target_country})",
                        "",
                        f"- Distributors: `{items[0]['search_queries']['local_distributors']}`",
                        f"- PCB / PCBA EMS: `{items[0]['search_queries']['local_pcba_ems']}`",
                        f"- Compliance: `{items[0]['search_queries']['local_compliance']}`",
                    ])
                lines.extend([
                    "",
                    "| " + " | ".join(hdr_cols) + " |",
                    "|" + "|".join(sep_cols) + "|",
                ])
                for it in items:
                    ds = next(iter(it["manufacturer_urls"].values()), "")
                    if not str(ds).startswith("http"):
                        ds = it["distributor_urls"]["aggregators"]["octopart"]
                    clone_s = f"WARN ({it['suspected_clone_suffix']})" if it["suspected_clone_suffix"] else "OK"
                    row_cells = [f"`{it['mpn']}`", str(it["qty"]), it["vendor_name"], clone_s, f"[PDF/Docs]({ds})"]
                    for lbl, (grp, key) in reg_cols:
                        row_cells.append(f"[{lbl}]({it['distributor_urls'][grp][key]})")
                    for clbl in custom_labels:
                        row_cells.append(f"[{clbl}]({it['distributor_urls']['custom'][clbl]})")
                    lines.append("| " + " | ".join(row_cells) + " |")
                out_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            else:
                out_p.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            return _fail(f"Cannot write --out file: {exc}")

    country_hdr = f" | country={target_country}" if target_country else ""
    omitted_hdr = f" | {dropped} omitted (pass --top 0 for all)" if dropped else ""
    print(
        f"BOM LOOKUP PLAN: {summary['unique_parts']} unique | {summary['included_parts']} emitted | "
        f"{missing_mpn_rows} missing MPN rows | {clone_warnings} clone-suffix warnings{country_hdr}{omitted_hdr}"
    )
    for it in items:
        flag = f" [CLONE: {it['suspected_clone_suffix']}]" if it["suspected_clone_suffix"] else ""
        print(f"  x{it['qty']:<4} {it['mpn']:<24} ({it['vendor_id']}){flag} -> {it['distributor_urls']['aggregators']['trustedparts_ecia']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    p_u = sub.add_parser("urls", help="Generate canonical OCM URLs, 4-region distributor links & search queries for one MPN.")
    p_u.add_argument("mpn", help="Manufacturer part number")
    p_u.add_argument("--vendor", default="auto", help=f"Vendor override (default: auto). Options: {', '.join(sorted(VENDORS))}")
    p_u.add_argument("--country", default=None, help="Optional target country/market for dynamic local distributor/EMS/compliance queries")
    p_u.add_argument("--extra-site", action="append", default=None, metavar="LABEL=URL", help="Repeatable custom distributor URL template containing {mpn}")
    p_u.add_argument("--json", action="store_true", help="Emit JSON output")
    p_u.set_defaults(func=cmd_urls)

    p_b = sub.add_parser("bom-plan", help="Generate a deduplicated datasheet & 4-region sourcing plan from a BOM CSV.")
    p_b.add_argument("bom", help="BOM CSV file")
    p_b.add_argument("--top", type=int, default=25, help="Maximum unique parts to include (default: 25; 0 = all; ICs ranked first)")
    p_b.add_argument("--regions", default="na,eu,asia", help="Comma-separated MD regional columns (options: na,eu,asia,jp,tr; default: na,eu,asia)")
    p_b.add_argument("--country", default=None, help="Optional target country/market for dynamic local distributor/EMS/compliance queries")
    p_b.add_argument("--extra-site", action="append", default=None, metavar="LABEL=URL", help="Repeatable custom distributor URL template containing {mpn}")
    p_b.add_argument("--out", default=None, help="Optional output file (.json or .md)")
    p_b.set_defaults(func=cmd_bom_plan)
    return ap


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
