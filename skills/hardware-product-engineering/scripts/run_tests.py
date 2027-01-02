#!/usr/bin/env python3
"""Regression test suite for hardware-product-engineering scripts."""
from __future__ import annotations

import json
import locale
import os
import subprocess
import sys
import tempfile
from pathlib import Path

S = Path(__file__).resolve().parent
VAL = S / "validate_skill.py"


def run(script: Path, *args: str):
    enc = (
        os.environ.get("PYTHONIOENCODING", "").split(":", 1)[0]
        or ("utf-8" if os.environ.get("PYTHONUTF8") == "1" else locale.getpreferredencoding(False))
    )
    r = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True, text=True, encoding=enc, errors="replace")
    return r.returncode, r.stdout, r.stderr


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    results: list[tuple[str, bool]] = []
    ue = S / "unit_economics.py"
    rp = S / "review_packet.py"

    # Hand calc (FX=50 EUR/USD): bom=10, pcb=2, pcba=3, enc=5 => ExW=20 USD; ship=0, customs=10% => landed=22 USD = 1100
    # sale=2400 VAT 20% => net=2000; gross=900 (45.0%)
    # dealer 25% => dealer_net=1500; profit=400 (26.7%)
    # fixed=180000 => BE direct=200, BE dealer=450
    c, o, e = run(
        ue, "--bom-usd", "10", "--pcb-usd", "2", "--pcba-usd", "3", "--enclosure-usd", "5",
        "--customs-pct", "10", "--currency", "EUR", "--fx-rate", "50", "--sale-price", "2400",
        "--vat-pct", "20", "--dealer-pct", "25", "--fixed-cost", "180000", "--qty", "100,500", "--json",
    )
    ok_fx = False
    if c == 0 and "Traceback" not in e:
        rows = json.loads(o)
        r0, r1 = rows[0], rows[1]
        ok_fx = (
            r0["exworks_usd"] == 20.0
            and r0["landed_cost"] == 1100.0
            and r0["net_sale"] == 2000.0
            and r0["gross_profit"] == 900.0
            and r0["gross_pct"] == 45.0
            and r0["dealer_net"] == 1500.0
            and r0["dealer_margin_pct"] == 26.7
            and r0["be_direct"] == 200
            and r0["be_dealer"] == 450
            and r0["unit_with_fixed"] == 2900.0
            and r1["unit_with_fixed"] == 1460.0
        )
    results.append(("unit_economics: hand-calc multi-currency (ExW/landed/margin/dealer/BE)", ok_fx))

    # Default USD (fx-rate=1.0): bom=10, sale=24 VAT 20% => net=20, gross=10 (50.0%)
    c, o, e = run(ue, "--bom-usd", "10", "--sale-price", "24", "--vat-pct", "20", "--json")
    ok_usd = c == 0 and json.loads(o)[0]["gross_pct"] == 50.0 and "Traceback" not in e
    results.append(("unit_economics: default USD (fx=1.0)", ok_usd))

    # LOW margin flag (explicit --vat-pct 20)
    c, o, e = run(ue, "--bom-usd", "30", "--fx-rate", "50", "--sale-price", "2400", "--vat-pct", "20", "--qty", "100")
    results.append(("unit_economics: <35% margin flags LOW", c == 0 and "LOW" in o and "Traceback" not in e))

    # Default VAT=0 (US/tax-excluded) and --duty-basis fob (19 U.S.C. 1401a)
    c_u, o_u, e_u = run(ue, "--bom-usd", "20", "--shipping-usd", "5", "--customs-pct", "10", "--duty-basis", "fob", "--sale-price", "49", "--json")
    ok_us = False
    if c_u == 0 and "Traceback" not in e_u:
        ru = json.loads(o_u)[0]
        # fob duty: 20*1.10 + 5 = 27.00; vat=0 => net=49.00
        ok_us = ru["net_sale"] == 49.0 and ru["landed_cost"] == 27.0
    results.append(("unit_economics: default VAT=0 & --duty-basis fob", ok_us))

    # Invalid inputs -> rc=2 (no traceback)
    c1, _, e1 = run(ue, "--bom-usd", "10", "--fx-rate", "0", "--sale-price", "100")
    c2, _, e2 = run(ue, "--bom-usd", "-1", "--fx-rate", "50", "--sale-price", "100")
    c3, _, e3 = run(ue, "--bom-usd", "10", "--fx-rate", "50", "--sale-price", "100", "--dealer-pct", "100")
    results.append(("unit_economics: invalid inputs rc=2 (no traceback)", all(x == 2 for x in (c1, c2, c3)) and all("Traceback" not in t for t in (e1, e2, e3))))

    # Unprofitable product -> be_direct is None
    c, o, e = run(ue, "--bom-usd", "50", "--fx-rate", "50", "--sale-price", "1200", "--fixed-cost", "50000", "--json")
    ok_loss = c == 0 and json.loads(o)[0]["be_direct"] is None
    results.append(("unit_economics: unprofitable returns be_direct=None", ok_loss))

    # Realistic net contribution: gross=900 (net=2000, landed=1100, sale=2400)
    # commission 18% on gross => 432, outbound=100, return 5% of net => 100, cloud 21000/100 => 210
    # net_contrib = 900 - 432 - 100 - 100 - 210 = 58.0; FX +15% => landed+165 => 58 - 165 = -107.0
    c, o, e = run(
        ue, "--bom-usd", "20", "--customs-pct", "10", "--fx-rate", "50", "--sale-price", "2400",
        "--vat-pct", "20", "--commission-pct", "18", "--commission-on-gross",
        "--outbound-ship", "100", "--return-pct", "5", "--cloud-total", "21000",
        "--fx-shock-pct", "15", "--qty", "100", "--json",
    )
    ok_nc = False
    if c == 0 and "Traceback" not in e:
        rn = json.loads(o)[0]
        ok_nc = rn["net_contribution"] == 58.0 and rn["fx_shock_contrib"] == -107.0 and rn["net_contrib_pct"] == 2.9
    results.append(("unit_economics: net contribution (gross comm, ship, RMA, cloud) & FX shock", ok_nc))

    # Text LOSS flag when net contribution turns negative
    c_l, o_l, e_l = run(
        ue, "--bom-usd", "20", "--customs-pct", "10", "--fx-rate", "50", "--sale-price", "2400",
        "--vat-pct", "20", "--commission-pct", "18", "--commission-on-gross",
        "--outbound-ship", "200", "--return-pct", "5", "--cloud-total", "21000", "--qty", "100",
    )
    results.append(("unit_economics: LOSS flag when net contribution <= 0", c_l == 0 and "LOSS" in o_l and "Net Contrib:" in o_l and "Traceback" not in e_l))

    c_b1, _, e_b1 = run(ue, "--bom-usd", "10", "--sale-price", "100", "--outbound-ship", "-5")
    c_b2, _, e_b2 = run(ue, "--bom-usd", "10", "--sale-price", "100", "--commission-pct", "100")
    results.append(("unit_economics: negative/invalid new flags rc=2", c_b1 == 2 and c_b2 == 2 and "Traceback" not in e_b1 + e_b2))

    # bom_triangulate tests
    bt = S / "bom_triangulate.py"
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        q_ok = td / "quotes_ok.csv"
        q_ok.write_text(
            "part,mpn,qty_per_board,supplier,region,channel,currency,unit_price,fx_to_usd,incoterm,shipping_usd,duty_pct,stock,quote_date,in_stock\n"
            "MCU,STM32G431VBT6,1,DigiKey,north_america,authorized,USD,5.20,1.0,EXW,0.10,0,500,2026-12-20,true\n"
            "MCU,STM32G431VBT6,1,Ozdisan,turkey_mena,authorized,USD,4.90,1.0,DDP,0,0,400,2026-12-25,true\n"
            "Buck,LM5164DDAR,1,TME,europe,authorized,EUR,2.50,1.08,CIF,0,5,1000,2026-12-22,yes\n"
            "Buck,LM5164DDAR,1,LCSC,asia,authorized,USD,2.76,1.0,EXW,0.10,10,2000,2026-12-28,1\n",
            encoding="utf-8",
        )
        c_ok, o_ok, e_ok = run(bt, str(q_ok), "--build-qty", "100", "--require-multi-region", "--as-of", "2026-12-29", "--json")
        ok_bt_clean = False
        if c_ok == 0 and "Traceback" not in e_ok:
            rep = json.loads(o_ok)
            # STM32 best = 4.90 DDP; LM5164 best = 2.50*1.08*1.05 = 2.835 CIF => total = 7.735
            ok_bt_clean = rep["parts_with_risk"] == 0 and rep["total_best_landed_usd"] == 7.735 and rep["total_auth_landed_usd"] == 7.735
        results.append(("bom_triangulate: clean 4-region Incoterms CSV rc=0", ok_bt_clean))

        q_risk = td / "quotes_risk.csv"
        q_risk.write_text(
            "part,mpn,qty_per_board,supplier,region,channel,currency,unit_price,fx_to_usd,incoterm,shipping_usd,duty_pct,stock,quote_date,in_stock\n"
            "Sensor,LD2410C,1,AliSeller,asia,marketplace,USD,3.00,1.0,DDP,0,0,50,2026-10-01,true\n"
            "Sensor,LD2410C,1,GhostShop,europe,authorized,USD,10.00,1.0,DDP,0,0,0,2026-12-28,false\n"
            "FET,IPT015N10N5,2,LCSC,asia,authorized,USD,1.20,1.0,EXW,0,0,1000,2026-12-28,true\n"
            "FET,IPT015N10N5,2,CatalogHi,north_america,authorized,USD,3.50,1.0,EXW,0,0,1000,2026-12-28,true\n"
            "FET,IPT015N10N5,2,Mouser,europe,authorized,USD,1.50,1.0,EXW,0,0,1000,2026-12-28,true\n",
            encoding="utf-8",
        )
        c_rk, o_rk, e_rk = run(bt, str(q_risk), "--build-qty", "100", "--as-of", "2026-12-29", "--json")
        ok_bt_risk = False
        if c_rk == 1 and "Traceback" not in e_rk:
            rep = json.loads(o_rk)
            by_mpn = {it["mpn"]: it for it in rep["items"]}
            sf = " ".join(by_mpn["LD2410C"]["flags"])
            ff = " ".join(by_mpn["IPT015N10N5"]["flags"])
            ok_bt_risk = (
                "LOW_SOURCES" in sf
                and "NO_AUTHORIZED_CHANNEL" in sf
                and "LOW_STOCK" in sf
                and "MISSING_OR_STALE_DATE" in sf
                and by_mpn["LD2410C"]["ghost_quotes_excluded"] == 1
                and "INFLATED_QUOTE" in ff
                and rep["total_auth_landed_usd"] is None
            )
        results.append(("bom_triangulate: flags single/broker/stock/stale/ghost/inflation", ok_bt_risk))

        c_mr, o_mr, _ = run(bt, str(q_risk), "--build-qty", "100", "--require-multi-region", "--as-of", "2026-12-29")
        results.append(("bom_triangulate: --require-multi-region flags SINGLE_REGION", c_mr == 1 and "SINGLE_REGION" in o_mr))

        q_open = td / "quotes_open_regions.csv"
        q_open.write_text(
            "part,mpn,qty_per_board,supplier,region,channel,currency,unit_price,fx_to_usd,incoterm,shipping_usd,duty_pct,stock,quote_date,in_stock\n"
            "MCU,ESP32-C6,1,BrazilDist,brazil,authorized,USD,3.20,1.0,DDP,0,0,500,2026-12-20,true\n"
            "MCU,ESP32-C6,1,IndiaDist,india,authorized,USD,3.10,1.0,DDP,0,0,500,2026-12-21,true\n"
            "MCU,ESP32-C6,1,Chip1Stop,japan,authorized,USD,3.30,1.0,DDP,0,0,500,2026-12-22,true\n",
            encoding="utf-8",
        )
        c_op, o_op, e_op = run(bt, str(q_open), "--build-qty", "100", "--require-multi-region", "--as-of", "2026-12-29", "--json")
        ok_op = c_op == 0 and "Traceback" not in e_op and json.loads(o_op)["regions_covered"] == ["brazil", "india", "japan"]
        results.append(("bom_triangulate: accepts arbitrary custom regions & emits regions_covered", ok_op))

        q_def = td / "quotes_defaults.csv"
        q_def.write_text(
            "mpn;supplier;region;channel;currency;unit_price;fx_to_usd;incoterm;shipping_usd_per_unit;duty_pct;stock;quote_date\n"
            "MCU1;AliShop;North America;;USD;1,00;1,0;DAP;2,00;10;0;2026-12-20\n"
            "MCU1;ShopB;north_america;;USD;10,00;1,0;DAP;2,00;10;500;2026-12-20\n",
            encoding="utf-8",
        )
        c_df, o_df, e_df = run(bt, str(q_def), "--build-qty", "100", "--require-multi-region", "--as-of", "2026-12-29", "--json")
        ok_df = False
        if c_df == 1 and "Traceback" not in e_df:
            rd = json.loads(o_df)
            it = rd["items"][0]
            fl = " ".join(it["flags"])
            # stock=0 excluded; DAP does not add 2.00 freight -> 10.00*1.10 = 11.00; North America == north_america
            ok_df = (
                it["ghost_quotes_excluded"] == 1
                and it["best_landed_usd"] == 11.0
                and "NO_AUTHORIZED_CHANNEL" in fl
                and "SINGLE_REGION" in fl
                and rd["regions_covered"] == ["north_america"]
            )
        results.append(("bom_triangulate: safe defaults, DAP prepaid, region norm & semicolon CSV", ok_df))

        q_fob = td / "quotes_fob.csv"
        q_fob.write_text(
            "mpn,supplier,region,channel,currency,unit_price,fx_to_usd,incoterm,shipping_usd_per_unit,duty_pct,stock,quote_date\n"
            "MCU2,DK,na,authorized,USD,10.0,1.0,FOB,2.0,10,500,2026-12-20\n"
            "MCU2,Mouser,eu,authorized,USD,10.0,1.0,FOB,2.0,10,500,2026-12-20\n",
            encoding="utf-8",
        )
        c_fb, o_fb, _ = run(bt, str(q_fob), "--build-qty", "100", "--duty-basis", "fob", "--as-of", "2026-12-29", "--json")
        # 10*1.10 + 2 = 13.00 (vs CIF 13.20)
        ok_fb = c_fb == 0 and json.loads(o_fb)["items"][0]["best_landed_usd"] == 13.0
        results.append(("bom_triangulate: --duty-basis fob excludes freight from duty", ok_fb))

        q_blank = td / "quotes_blank_stock.csv"
        q_blank.write_text(
            "mpn;supplier;region;channel;currency;unit_price;fx_to_usd;incoterm;shipping_usd_per_unit;duty_pct;stock;quote_date;in_stock\n"
            "EXP1;DK;na;authorized;USD;1,234.56;1.0;DDP;0;0;;2026-12-20;yes\n"
            "EXP1;TME;eu;authorized;USD;1.234,56;1.0;DDP;0;0;;2026-12-20;yes\n",
            encoding="utf-8",
        )
        c_bl, o_bl, e_bl = run(bt, str(q_blank), "--build-qty", "100", "--as-of", "2026-12-29", "--json")
        ok_bl = False
        if c_bl == 1 and "Traceback" not in e_bl:
            rb = json.loads(o_bl)
            itb = rb["items"][0]
            ok_bl = itb["best_landed_usd"] == 1234.56 and "UNKNOWN_STOCK" in itb["flags"] and itb["live_sources"] == 2
        results.append(("bom_triangulate: blank stock respects in_stock + 1,234.56 & 1.234,56", ok_bl))

        # M11: explicit qty mismatch vs blank default
        q_qm = td / "quotes_qmm.csv"
        q_qm.write_text(
            "mpn,supplier,region,channel,currency,unit_price,fx_to_usd,incoterm,shipping_usd,duty_pct,stock,quote_date,qty_per_board\n"
            "M1,DK,na,authorized,USD,1.0,1.0,DDP,0,0,500,2026-12-20,4\n"
            "M1,Mouser,eu,authorized,USD,1.1,1.0,DDP,0,0,500,2026-12-20,\n"
            "M2,DK,na,authorized,USD,1.0,1.0,DDP,0,0,500,2026-12-20,2\n"
            "M2,Mouser,eu,authorized,USD,1.1,1.0,DDP,0,0,500,2026-12-20,4\n",
            encoding="utf-8",
        )
        c_qm, o_qm, e_qm = run(bt, str(q_qm), "--build-qty", "10", "--as-of", "2026-12-29", "--json")
        ok_qm = False
        if c_qm == 1 and "Traceback" not in e_qm:
            by_m = {it["mpn"]: it for it in json.loads(o_qm)["items"]}
            ok_qm = (
                by_m["M1"]["qty_per_board"] == 4 and "QTY_MISMATCH" not in " ".join(by_m["M1"]["flags"])
                and by_m["M2"]["qty_per_board"] == 4 and "QTY_MISMATCH" in " ".join(by_m["M2"]["flags"])
                and "separate BOM" in " ".join(by_m["M2"]["flags"])
            )
        results.append(("bom_triangulate: QTY_MISMATCH only for conflicting explicit qty_per_board", ok_qm))

        c_e1, _, er1 = run(bt, str(td / "missing.csv"))
        q_bad = td / "bad.csv"
        q_bad.write_text("mpn,supplier\nX,Y\n", encoding="utf-8")
        c_e2, _, er2 = run(bt, str(q_bad))
        q_bad2 = td / "bad2.csv"
        q_bad2.write_text("mpn,supplier,unit_price,incoterm\nX,Y,1.0,BOGUS\n", encoding="utf-8")
        c_e3, _, er3 = run(bt, str(q_bad2))
        results.append(("bom_triangulate: invalid CSV/args rc=2 (no traceback)", all(x == 2 for x in (c_e1, c_e2, c_e3)) and all("Traceback" not in s for s in (er1, er2, er3))))

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        (td / "summary.txt").write_text("Cost 10.71 USD", encoding="utf-8")
        tpl = td / "prompt.txt"
        tpl.write_text("Review:\n{file:summary.txt}\n", encoding="utf-8")
        log = td / "review-log.md"
        c, o, e = run(rp, "--template", str(tpl), "--root", str(td), "--role", "adversarial", "--log", str(log), "--print")
        results.append((
            "review_packet: {file:...} + adversarial role + audit log",
            c == 0 and "Cost 10.71 USD" in o and "how to falsify" in o and log.is_file() and "Cost 10.71 USD" in log.read_text(encoding="utf-8"),
        ))

        tpl_esc = td / "esc.txt"
        tpl_esc.write_text("{file:../outside.txt}\n", encoding="utf-8")
        c, _, e = run(rp, "--template", str(tpl_esc), "--root", str(td))
        results.append(("review_packet: path traversal rejected rc=2", c == 2 and "forbidden" in e.lower()))

        tpl_miss = td / "miss.txt"
        tpl_miss.write_text("{file:missing.txt}\n", encoding="utf-8")
        c, _, e = run(rp, "--template", str(tpl_miss), "--root", str(td))
        results.append(("review_packet: missing file rc=2", c == 2 and "Missing" in e))

        tpl_cmd = td / "cmd.txt"
        tpl_cmd.write_text("{cmd:echo HELLO}\n", encoding="utf-8")
        c_no, _, e_no = run(rp, "--template", str(tpl_cmd), "--root", str(td))
        c_yes, o_yes, _ = run(rp, "--template", str(tpl_cmd), "--root", str(td), "--allow-cmd", "--print")
        results.append(("review_packet: {cmd:...} gated behind --allow-cmd", c_no == 2 and "--allow-cmd" in e_no and c_yes == 0 and "HELLO" in o_yes))

        (td / "untrusted.md").write_text("Docs mention {cmd:echo PWNED_INJECTION} safely.\n", encoding="utf-8")
        tpl_inj = td / "inj.txt"
        tpl_inj.write_text("Check:\n{file:untrusted.md}\n", encoding="utf-8")
        c_i1, o_i1, _ = run(rp, "--template", str(tpl_inj), "--root", str(td), "--print")
        c_i2, o_i2, _ = run(rp, "--template", str(tpl_inj), "--root", str(td), "--allow-cmd", "--print")
        results.append((
            "review_packet: {cmd:...} inside embedded file is NEVER expanded",
            c_i1 == 0 and "{cmd:echo PWNED_INJECTION}" in o_i1
            and c_i2 == 0 and "{cmd:echo PWNED_INJECTION}" in o_i2 and "cmd: echo PWNED_INJECTION" not in o_i2,
        ))

    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----\nFAKEVALUE\n"  # split, so that no scanner takes this file for a leak
        fake_token = "gh" + "p_" + "FAKEVALUE" * 4

        def packet(body: str, *args: str):
            (td / "t.txt").write_text(body, encoding="utf-8")
            return run(rp, "--template", str(td / "t.txt"), "--root", str(td), "--out", str(td / "packet.txt"), *args)

        bad_names = [".env", ".env.production", "prod.env", "SECRETS.h", "wifi_secrets.h", "mqtt-credentials.json", "credentials", "id_ed25519", "id_ed25519_prod", "id_rsa.bak", "mosquitto.passwd", "passwd.txt", "prod.env.bak", "server.key", "push.p8", ".npmrc",
                     "secrets/wifi.h", "prod.template.key", ".env.example.local"]
        good_names = [".env.example", "secrets.h.example", "secrets.example.h", "ca_root.pem", "id_rsa.pub", "keyboard.txt", "secretary.md", "environment.txt"]
        for n in bad_names + good_names:
            (td / n).parent.mkdir(exist_ok=True)
            (td / n).write_text("FAKEVALUE\n", encoding="utf-8")
        refused = [packet("{file:" + n + "}") for n in bad_names] + [packet("{cmd:cat .env}", "--allow-cmd"),  packet("{cmd:cat \"secrets/wifi.h\"|sort}", "--allow-cmd")]
        nothing_written = not (td / "packet.txt").exists()
        results.append(("review_packet: files that usually hold credentials are refused, value not printed", nothing_written and all(
            c == 2 and "credentials" in e and "FAKEVALUE" not in o + e for c, o, e in refused)))
        lists_env = ["env", "printenv API_KEY", "export -p", "true && env", "/usr/bin/env | sort", "(env)"]
        results.append(("review_packet: commands that list the environment are refused, others are not", all(
            packet("{cmd:" + k + "}", "--allow-cmd")[0] == 2 for k in lists_env) and all(packet("{cmd:" + k + "}", "--allow-cmd")[0] == 0 for k in ("echo environment set up", "echo set -e"))))
        (td / "packet.txt").unlink()
        results.append(("review_packet: sample files and look-alike names still work", all(packet("{file:" + n + "}")[0] == 0 for n in good_names)))

        (td / "packet.txt").unlink()
        (td / "ota.bin").write_bytes(b"\x00\x01FAKEVALUE")
        c, o, e = packet("{file:ota.bin}")
        results.append(("review_packet: binary file is refused", c == 2 and "Binary" in e and not (td / "packet.txt").exists()))
        (td / "notes.txt").write_text("log\n" + fake_pem, encoding="utf-8")
        (td / "key.pem").write_text(fake_pem, encoding="utf-8")
        (td / "build.log").write_text("token " + fake_token + "\n", encoding="utf-8")
        hidden = [packet("{file:notes.txt}"), packet("{file:build.log}"), packet("pasted " + fake_token), packet("{file:key.pem}"), packet("broker mqtts://dev:" + "FAKEVALUE@broker.local"),
                  packet("{cmd:" + f'"{sys.executable}" -c "print(open(\'notes.txt\').read())"' + "}", "--allow-cmd")]
        results.append(("review_packet: private key or token in a file, the template, or command output is refused", not (td / "packet.txt").exists() and all(
            c == 2 and "token" in e and "FAKEVALUE" not in o + e for c, o, e in hidden)))

    c, o, e = run(VAL, str(S.parent))
    results.append(("package: validate_skill (0 errors, 0 warnings)", c == 0 and "WARNING:" not in o and "ALL CHECKS PASSED" in o))

    for name, ok in results:
        print("PASS  " if ok else "FAIL  ", name)
    failed = sum(not ok for _, ok in results)
    print(f"{len(results) - failed}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
